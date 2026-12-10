"""Owner-initiated Bilibili reads using the durable task queue."""

import asyncio
from collections import deque
from datetime import datetime, time as daytime
from hashlib import sha256
import json
import os
import re
from zoneinfo import ZoneInfo

from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId, key
from fat_fish.core.identity import Role
from fat_fish.external_platform.authorization_expiry import parse_expiry
from fat_fish.external_platform.dsh_evidence import CandidateBatchChoice, CandidateChoice, permits_summary_evidence
from fat_fish.integrations import bilibili_read
from fat_fish.external_platform.dsh_sessions import SessionScope
from fat_fish.external_platform.bili_search import (
    MAX_SEARCH_PAGE, RETRYABLE_SEARCH_ERRORS, discover_videos, public_query, related_videos, search_videos,
    read_video_play_count,
)
from fat_fish.persona.chat_settings import ChatSettings, feature_enabled
from fat_fish.tasks.activity_window import due_slot, validate_window
from fat_fish.tasks.executor import ReadExecutor, ReadSlice
from fat_fish.tasks.scheduler import ReadScheduler
from fat_fish.tasks.store import (
    DEFAULT_ASSISTANT_EXPLORATION_ROUNDS, DEFAULT_EXPLORATION_ROUNDS, DEFAULT_EXPLORATION_VIDEOS,
    MAX_EXPLORATION_VIDEOS, TaskStore,
)


MIN_EXPLORATION_VIDEO_VIEWS = 300
PRIVATE_RECOMMENDATION_SUBTITLE_CHARS = 2200
PRIVATE_RECOMMENDATION_SUBTITLE_LINES = 36


class ExplorationAlreadyRead(ValueError):
    """The selected content already has a reading or an exploration in progress."""


class OwnerReadTasks:
    def __init__(self, path, runtime, settings, *, summarizer=None, memory_handoff=None, maintenance=None,
                 autonomous_comments=None, autonomous_likes=None, autonomous_favorites=None, vision_provider=None,
                 dm_revision=None, learn_interests=None, card_indexed=None, card_requester=None,
                 mention_classifier=None, public_text=None, lookup_public_card=None):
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
                or not ChatSettings.assistant_learning_enabled(await asyncio.to_thread(self.settings), bot)):
            return
        topics = await public_interest_tags(evidence)
        if topics:
            await asyncio.to_thread(self.learn_interests, bot, source, topics, authorize=allowed)

    async def requested_card(self, message, principal, target, receipt):
        service = self.autonomous_comments
        reference = bilibili_read.resolve(target)
        if (service is None or reference is None or reference.kind not in {"video", "dynamic"}
                or not await asyncio.to_thread(self._requested_card_authorized, message, principal)):
            return
        revision = await asyncio.to_thread(service.revision)
        learning = self.learn_interests is not None and ChatSettings.assistant_learning_enabled(
            await asyncio.to_thread(self.settings), os.getenv("FFA_BILI_BOT_UID"))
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

    async def _account_reply_slice(self, lease, message, session_scope, authorize):
        from fat_fish.external_platform.bili_reply_candidates import (
            account_reply_notices, mention_admission_rejection, read_mention_context, read_reply_context, refresh_reply_actor,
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
                intent, reason = await self._classify_reply_mention(message, proof, may_reply)
                if reason and (reason != "mention_classification_unavailable" or not direct_context):
                    return next_notice(reason)
                if intent is None:
                    intent = {"action": "ordinary"}
                updated = {key: value for key, value in checkpoint.items() if key not in {"reply_context", "reply_text"}}
                return ReadSlice({**updated, "mention_intent": intent}, resume_after=0)
        if "reply_context" not in checkpoint:
            context = None
            explicit_read = intent is not None and intent["action"] == "read"
            contextual_reply = candidate.get("trigger") in {"owned_post_comment", "direct_reply"}
            if self.lookup_public_card is not None and (explicit_read or contextual_reply):
                context = await read_reply_context(target, proof, may_reply, intent=intent if explicit_read else None, coords=coords,
                                                   allow_fetch=allowed, lookup_public_card=self.lookup_public_card)
            elif explicit_read:
                context = await read_mention_context(target, proof, may_reply, intent=intent, coords=coords, allow_fetch=allowed)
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

    @staticmethod
    def _read_mention_intent(value, target):
        from fat_fish.external_platform.bili_reply_candidates import mention_intent

        reference = bilibili_read.resolve(target) if isinstance(target, str) else None
        if reference is not None and value == {"action": "ordinary"}:
            return value
        if reference is not None and isinstance(value, dict) and value.get("action") == "read":
            return mention_intent(value, reference.kind)
        return None

    def _mention_may_read(self, proof):
        from fat_fish.external_platform.bili_reply_candidates import mention_actor_allowed

        return mention_actor_allowed(self.runtime(), self.store.path.with_name("ffa-external-policy.db"),
                                     os.getenv("FFA_BILI_BOT_UID"), proof)

    async def _direct_video_context(self, proof, target):
        reference = bilibili_read.resolve(target) if isinstance(target, str) else None
        return (self.lookup_public_card is not None and reference is not None and reference.kind == "video"
                and proof["candidate"].get("trigger") == "direct_reply"
                and await asyncio.to_thread(self._mention_may_read, proof))

    async def _classify_reply_mention(self, message, proof, authorize):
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

    async def _explore_subtitle_parts(self, progress, authorize):
        from fat_fish.integrations.bili_chat_video import read_video_subtitle_part

        base = progress["base"]
        collected = progress["collected"]
        reference = bilibili_read.resolve(base["source"]["url"])
        if reference is None or reference.kind != "video":
            raise ValueError("Invalid subtitle source")
        parts = base["metadata"]["parts"]
        recorded = {row["number"]: row for row in collected}
        part = next((row for row in parts if row["number"] not in recorded), None)
        if part is not None:
            result = await read_video_subtitle_part(
                reference, part, account_reads=progress.get("account_reads", False),
                authorize=authorize, include_incomplete=True, extended=True,
            )
            if not await authorize():
                raise PermissionError("Exploration grant changed")
            evidence = {"number": part["number"], "cid": part["cid"],
                        "state": result["subtitle_read"], "authentication": result.get("authentication", "anonymous")}
            if result["subtitle_read"] == "complete":
                track = result["subtitles"]
                evidence.update(language=track["language"], start_seconds=track["coverage_start_seconds"],
                                end_seconds=track["coverage_end_seconds"], text=result["text"])
                if collected_at := track.get("collected_at"):
                    evidence["collected_at"] = collected_at
            elif track := result.get("public_subtitles") or (
                    result.get("subtitles") if evidence["authentication"] == "anonymous" else None):
                evidence["text"] = "\n".join(cue["text"] for cue in track["sample"][:12])[:700]
            if (evidence["state"] != "complete" and evidence["authentication"] == "verified_bot"
                    and progress.get("account_reads") and isinstance(result.get("subtitles"), dict)):
                evidence["private_sample"] = "\n".join(
                    cue["text"] for cue in result["subtitles"].get("sample", ())[:36]
                )[:2200]
            recorded[part["number"]] = evidence
            if evidence["state"] != "cooldown":
                return ReadSlice({"subtitle_parts_pending": {**progress, "collected": list(recorded.values())}},
                                 resume_after=0)
        collected = [recorded.get(row["number"], {"number": row["number"], "cid": row["cid"],
                                                  "state": "not_attempted"}) for row in parts]
        complete = [row for row in collected if row["state"] == "complete"]
        private = progress.get("account_reads") and any(
            row.get("authentication") == "verified_bot"
            and (row["state"] == "complete" or row.get("private_sample")) for row in collected
        )
        fields = ("aid", "parts", "part_count", "duration_seconds")
        signature = {name: base["metadata"].get(name) for name in fields}
        if part is None:
            current = json.loads(await bilibili_read.read_target(reference.url, public_only=True))
            if not await authorize():
                raise PermissionError("Exploration grant changed")
            if (current.get("source") != base["source"] or current.get("authentication") != "anonymous"
                    or any(current.get("metadata", {}).get(name) != value for name, value in signature.items())):
                return ReadSlice({"source": base["source"], "status": "unavailable",
                                  "subtitle_read": "source_unverified"}, failed=True)
        resume = {"signature": signature, "collected": [
            row for row in complete if row.get("authentication") == "anonymous"
        ]}
        text = "\n".join(
            f'P{row["number"]}：\n{material}' for row in collected
            if (material := row.get("text") if row["state"] == "complete" else row.get("private_sample"))
        )
        projected = [{key: value for key, value in row.items() if key not in {"text", "private_sample"}}
                     for row in collected]
        document = {**base, "origin": "bot_exploration", "subtitle_parts": projected,
                    "text": text, "subtitle_read": "incomplete"}
        if len(complete) == len(parts):
            document.update(status="complete", subtitle_read="complete",
                            authentication="verified_bot" if private else "anonymous",
                            reading_mode="account_subtitles" if private else "public_subtitles",
                            coverage=f"完成全部 {len(complete)} 个分 P 的字幕阅读。")
            return ReadSlice({"summary_evidence": document}, resume_after=0)
        document.update(status="partial", subtitle_resume=resume,
                        coverage="仅依据已取得的字幕，未读取的部分不作推断。")
        if private:
            document.update(authentication="verified_bot", reading_mode="account_subtitles")
        if part is not None:
            document["reason"] = "B 站暂时限制了读取。"
            if text:
                return ReadSlice({"summary_evidence": document}, resume_after=0)
            return ReadSlice(document)
        if private:
            return ReadSlice({"summary_evidence": document}, resume_after=0)
        if not text:
            document["text"] = "\n".join(row.get("text", "") for row in collected)[:900]
        return ReadSlice({"context_evidence": document}, resume_after=0)

    async def _explore_public_context(self, checkpoint, authorize, *, owner_interest=False, lease=None):
        from fat_fish.external_platform.bili_media import read_video_frames
        from fat_fish.integrations.bili_chat_video import focused_video_read
        from fat_fish.memory.experience import sensitive_information

        evidence = dict(checkpoint["context_evidence"])
        source = evidence.get("source", {})
        reference = bilibili_read.resolve(source.get("url") or "")
        metadata = evidence.get("metadata", {})
        if (reference is None or reference.kind != "video" or source.get("native_id") != reference.native_id
                or evidence.get("authentication") != "anonymous" or not metadata.get("aid")):
            return ReadSlice({"status": "unavailable", "reason": "exploration_evidence_unavailable"}, failed=True)

        for field in ("comments", "danmaku"):
            if field in evidence:
                continue
            snapshot = json.loads(await focused_video_read(
                reference.url, {field}, 1, account_reads=False, authorize=authorize, preloaded=evidence, expanded=True,
            ))
            if not await authorize():
                raise PermissionError("Exploration grant changed")
            sample = snapshot.get(field, {})
            if snapshot.get("read_throttled") or sample.get("status") == "blocked":
                return ReadSlice({"source": source, "status": "unavailable", "reason": "exploration_platform_restricted"},
                                 failed=True)
            items = []
            seen = set()
            for row in sample.get("items", ()):
                text = row["text"].strip()
                if not text or text in seen or sensitive_information(text):
                    continue
                seen.add(text)
                item = {"text": text[:95]}
                if field == "danmaku":
                    item["time_seconds"] = row["time_seconds"]
                items.append(item)
            evidence[field] = {"status": sample.get("status"), "items": items}
            return ReadSlice({"context_evidence": evidence}, resume_after=0)

        first_part = next((part for part in metadata.get("parts", ()) if part.get("number") == 1), None)
        if ("vision" not in evidence and first_part is not None and not evidence.get("text")
                and lease is not None and lease.payload["exploration"].get("seed") and callable(self.vision_provider)):
            from fat_fish.external_platform.bili_video_vision import analyze_public_video, vision_config

            def may_upload():
                plan = lease.payload["exploration"]
                return (self.store.authorizes_effect(lease) and self._account_current(lease.payload)
                        and self.authorized(self._source_message(lease.payload), lease.payload["principal"])
                        and self._exploration_live(plan, lease.payload["principal"]))

            config = vision_config()
            if config and await authorize():
                observed = await analyze_public_video(
                    reference.url, cid=first_part["cid"], duration=first_part["duration_seconds"], config=config,
                    workspace=self.store.path.parent.resolve() / "ffa-public-vision",
                    lookup=self.vision_provider, authorize=may_upload,
                    claim=lambda: may_upload() and self.store.claim_media_dispatch(lease, "exploration_vision"),
                    read_main_visual=len(metadata["parts"]) == 1 and first_part["duration_seconds"] <= 12,
                )
                evidence["vision"] = observed.get("vision", {"status": "unavailable"})
                if observed.get("status") == "complete" and observed.get("reading_mode") == "public_visual_main":
                    evidence.update(coverage=observed["coverage"], status="complete",
                                    reading_mode="public_visual_main", text=observed["text"])
                    return ReadSlice({"summary_evidence": evidence}, resume_after=0)
                return ReadSlice({"context_evidence": evidence}, resume_after=0)
        if "local_media" not in evidence and first_part is not None:
            snapshot = json.loads(await focused_video_read(
                reference.url, {"frames", "audio"}, 1, account_reads=True, authorize=authorize, preloaded=evidence,
            ))
            if snapshot.get("read_throttled"):
                return ReadSlice({"source": source, "status": "unavailable", "reason": "exploration_platform_restricted"},
                                 failed=True)
            if snapshot.get("frames", {}).get("status") == "requires_queued_analysis":
                if not await authorize():
                    raise PermissionError("Exploration grant changed")
                media = await read_video_frames(
                    reference.url, cid=first_part["cid"], duration=first_part["duration_seconds"], include_audio=True,
                    public_workspace=self.store.path.parent.resolve() / "ffa-public-exploration",
                )
                if not await authorize():
                    raise PermissionError("Exploration grant changed")
                audio = media.get("audio", {})
                evidence["local_media"] = {"status": media.get("status"), "frame_seconds": media.get("requested_sample_seconds"),
                                           "audio_signal": audio.get("status")}
                return ReadSlice({"context_evidence": evidence}, resume_after=0)

        description = evidence.get("description") or ""
        if not isinstance(description, str) or sensitive_information(description):
            description = ""
        description = description.strip()[:500]
        title = metadata.get("title")
        title_available = (owner_interest and isinstance(title, str) and title.strip()
                           and not sensitive_information(title))
        if not (title_available or description or evidence.get("text")
                or evidence.get("vision", {}).get("observations")
                or any(evidence[name]["items"] for name in ("comments", "danmaku"))):
            return ReadSlice({"source": source, "status": "unavailable", "reason": "exploration_evidence_unavailable"},
                             failed=True)
        projected = {key: evidence[key] for key in ("collected_at", "subtitle_read", "subtitle_parts",
                                                     "subtitle_resume", "comments", "danmaku", "local_media", "vision")
                     if key in evidence}
        projected.update(source=source, metadata={key: metadata[key] for key in ("title", "author", "duration_seconds")
                                                  if key in metadata},
                         description=description, text=evidence.get("text", ""), status="partial",
                         origin="bot_exploration", authentication="anonymous", reading_mode="public_context_sample",
                         coverage="仅使用实际取得的公开标题、简介、部分字幕和互动样本。讨论反映观众观点，不能当成画面或声音。"
                                  "本地抽帧和音频信号只证明取样，不代表理解画面、听懂声音或完整阅读。")
        progress = {"summary_evidence": projected}
        if owner_interest and first_part is not None:
            progress["recommendation_subtitle_part"] = {
                key: first_part[key] for key in ("number", "cid", "duration_seconds") if key in first_part
            }
        return ReadSlice(progress, resume_after=0)

    async def _explore_slice(self, lease, scope, authorize):
        plan = lease.payload["exploration"]
        checkpoint = lease.checkpoint or {}
        owner_interest = plan.get("kind") == "owner"
        if not await authorize():
            raise PermissionError("Exploration grant changed")
        if "batch_selection" in checkpoint:
            if not await asyncio.to_thread(self.store.submit_exploration_items, lease, checkpoint["batch_selection"]):
                raise PermissionError("Exploration lease changed")
            return ReadSlice({"batch_wait": True}, resume_after=5)
        if checkpoint.get("batch_wait"):
            outcomes = await asyncio.to_thread(self.store.exploration_item_results, lease.task_id)
            if any(state in {"queued", "leased", "cancelling"} for state, _ in outcomes):
                return ReadSlice(checkpoint, resume_after=5)
            return ReadSlice({"status": "batch_complete", "attempted": len(outcomes),
                              "recommendation_review": bool(plan.get("deliver_on_complete")),
                              "items": [item for state, item in outcomes
                                        if state == "succeeded" and item.get("status") in {"complete", "partial"}]})
        if "subtitle_parts_pending" in checkpoint:
            return await self._explore_subtitle_parts(checkpoint["subtitle_parts_pending"], authorize)
        if "context_evidence" in checkpoint:
            return await self._explore_public_context(checkpoint, authorize, owner_interest=owner_interest, lease=lease)
        selection = checkpoint.get("selection") or plan.get("seed") or plan.get("batch_target")
        if selection:
            reference = bilibili_read.resolve(selection)
            if reference is None or reference.kind not in {"video", "dynamic"}:
                raise ValueError("Invalid selected candidate")
            if reference.kind == "video" and reference.native_id.startswith("av"):
                resolved = await bilibili_read.canonical_video_reference(reference)
                if not await authorize():
                    raise PermissionError("Exploration grant changed")
                if resolved is None:
                    return ReadSlice({"status": "unavailable", "reason": "video_source_unverified"}, failed=True)
                reference = resolved
            if plan.get("batch_parent"):
                try:
                    await asyncio.to_thread(bilibili_read._check_bili_cooldown)
                except bilibili_read.BiliTrafficPaused:
                    return ReadSlice({"status": "paused", "reason": "B 站暂时限制了读取。"})
            principal = lease.payload.get("principal")
            explicit = bool(plan.get("seed"))
            verify_explicit = explicit and self.lookup_public_card is not None
            preloaded = None
            if verify_explicit and reference.kind == "dynamic":
                card = await self.lookup_public_card(reference.url)
                if not await authorize():
                    raise PermissionError("Exploration grant changed")
                if (card and card.get("url") == reference.url and card.get("synopsis")
                        and (card.get("provenance") or {}).get("coverage") == "dynamic_body"):
                    from fat_fish.external_platform.bili_card_evidence import evidence_versions

                    preloaded = json.loads(await bilibili_read.read_target(
                        reference.url, include_comments=True, public_only=True,
                    ))
                    if not await authorize():
                        raise PermissionError("Exploration grant changed")
                    provenance = card.get("provenance") or {}
                    if provenance in evidence_versions(reference, preloaded):
                        return ReadSlice(self._compact_exploration({
                            **preloaded, "origin": "bot_exploration", "summary": {
                                "status": "generated", "text": card["synopsis"],
                            }, "experience": "duplicate",
                        }))
            if await asyncio.to_thread(self.store.exploration_source_seen, plan["bot"], principal,
                                       reference.url, task=lease.task_id, explicit=explicit, refresh=verify_explicit):
                return ReadSlice({"status": "skipped", "reason": "source_already_explored"})
            if reference.kind == "video" and not explicit:
                try:
                    views = await read_video_play_count(reference.url)
                except bilibili_read.BiliTrafficPaused:
                    return ReadSlice({"status": "paused", "reason": "exploration_platform_restricted"})
                if not await authorize():
                    raise PermissionError("Exploration grant changed")
                if views is None:
                    return ReadSlice({"status": "skipped", "reason": "video_views_unavailable"})
                if views < MIN_EXPLORATION_VIDEO_VIEWS:
                    return ReadSlice({"status": "skipped", "reason": "video_views_too_low"})
            if not await asyncio.to_thread(
                self.store.reserve_exploration_source, plan["bot"], reference.url, lease.task_id,
                principal=principal, explicit=explicit, refresh=verify_explicit,
            ):
                return ReadSlice({"status": "skipped", "reason": "source_already_explored"})
            reading_private = (explicit or owner_interest) and await asyncio.to_thread(
                self._private_exploration_allowed, plan, principal,
            )
            if reference.kind == "video":
                from fat_fish.integrations.bili_chat_video import video_overview
                evidence, _ = await video_overview(reference.url, account_reads=False, authorize=authorize, extended=True)
            else:
                evidence = preloaded
                if evidence is None:
                    evidence = json.loads(await bilibili_read.read_target(
                        reference.url, include_comments=True, public_only=True,
                    ))
            if (reference.kind == "dynamic" and reading_private and evidence.get("status") != "complete"
                    and evidence.get("status") in {"partial", "unavailable"} and await authorize()):
                private_doc = json.loads(await bilibili_read.read_target(reference.url, include_comments=True,
                                                                         owner_dynamic=True, public_only=False))
                if (private_doc.get("status") == "complete" and private_doc.get("authentication") == "verified_bot"
                        and private_doc.get("source") == evidence.get("source")):
                    evidence = private_doc
            if not await authorize():
                raise PermissionError("Exploration grant changed")
            if evidence.get("status") in {"partial", "complete"} and (
                    permits_summary_evidence(evidence) or reading_private and evidence.get("authentication") == "verified_bot"
            ):
                if owner_interest and evidence.get("subtitle_read") == "cooldown":
                    return ReadSlice({"source": evidence["source"], "status": "paused", "reason": "B 站暂时限制了读取。"})
                parts = evidence.get("metadata", {}).get("parts", [])
                if reference.kind == "video" and parts and len(parts) == evidence["metadata"].get("part_count"):
                    resume = await asyncio.to_thread(
                        self.store.resumable_exploration_parts, lease.task_id, plan["bot"], reference.url,
                    )
                    signature = {name: evidence["metadata"].get(name)
                                 for name in ("aid", "parts", "part_count", "duration_seconds")}
                    collected = resume.get("collected", []) if resume.get("signature") == signature else []
                    return ReadSlice({"subtitle_parts_pending": {"base": evidence, "collected": collected,
                                                                  "account_reads": reading_private}}, resume_after=0)
                if (reference.kind == "video" and evidence["status"] == "partial" and evidence.get("metadata", {}).get("aid")
                        and evidence.get("subtitle_read") not in {"cooldown", "source_unverified"}):
                    return ReadSlice({"context_evidence": evidence}, resume_after=0)
                return ReadSlice({"summary_evidence": {**evidence, "origin": "bot_exploration"}}, resume_after=0)
            return ReadSlice(evidence, failed=True)
        if owner_interest:
            return await self._owner_candidate_slice(lease, checkpoint, authorize)
        if "candidates" in checkpoint:
            shortlist = min(plan.get("videos_per_run", DEFAULT_EXPLORATION_VIDEOS), MAX_EXPLORATION_VIDEOS)
            items = checkpoint["candidates"][:shortlist]
            if not items:
                return ReadSlice({"status": "skipped", "reason": "candidates_exceed_read_budget"})
            probes = checkpoint.get("subtitle_probes", [])
            outcome = await bilibili_read.probe_public_video_subtitles(items[len(probes)]["url"])
            if not await authorize():
                raise PermissionError("Exploration grant changed")
            if outcome == "blocked":
                return ReadSlice({"status": "unavailable", "reason": "subtitle_catalog_blocked"}, failed=True)
            probes = [*probes, outcome if outcome in {"listed", "empty", "over_budget"} else "unavailable"]
            if len(probes) < len(items):
                return ReadSlice({"candidates": items, "subtitle_probes": probes}, resume_after=0)
            readable = [item if outcome == "listed" else {**item, "subtitle_catalog": outcome}
                        for item, outcome in zip(items, probes)]
            return ReadSlice({"readable_candidates": readable}, resume_after=0)
        if "readable_candidates" in checkpoint:
            items = checkpoint["readable_candidates"]
            maximum = min(len(items), plan.get("videos_per_run", 1))
            choose_many = getattr(self.summarizer, "choose_many", None)
            if maximum > 1 and callable(choose_many):
                choice = await choose_many(scope, plan["topic"], items, maximum, authorize)
                if not await authorize():
                    raise PermissionError("Exploration grant changed")
                if not isinstance(choice, CandidateBatchChoice):
                    return ReadSlice({"status": "unavailable", "reason": "runtime_unavailable"}, failed=True)
                if choice.reason:
                    failed = choice.reason in {"runtime_unavailable", "invalid_candidates"}
                    return ReadSlice({"status": "unavailable" if failed else "skipped", "reason": choice.reason},
                                     failed=failed)
                catalog = {row["url"]: row.get("subtitle_catalog") == "empty" for row in items}
                if (not 1 <= len(choice.urls) <= maximum or len(set(choice.urls)) != len(choice.urls)
                        or any(url not in catalog for url in choice.urls)):
                    return ReadSlice({"status": "skipped", "reason": "invalid_choice"})
                if len(choice.urls) == 1:
                    target = choice.urls[0]
                    return ReadSlice({"selection": target, "no_public_track": catalog[target]}, resume_after=0)
                return ReadSlice({"batch_selection": [[url, catalog[url]] for url in choice.urls]}, resume_after=0)
            if not callable(getattr(self.summarizer, "choose", None)):
                return ReadSlice({"status": "unavailable", "reason": "runtime_unavailable"}, failed=True)
            choice = await self.summarizer.choose(scope, plan["topic"], items, authorize)
            if not await authorize():
                raise PermissionError("Exploration grant changed")
            if choice is None:
                choice = CandidateChoice(reason="runtime_unavailable")
            if isinstance(choice, CandidateChoice) and choice.reason is not None:
                failed = choice.reason in {"runtime_unavailable", "invalid_candidates"}
                return ReadSlice({"status": "unavailable" if failed else "skipped", "reason": choice.reason},
                                 failed=failed)
            selection = choice.url if isinstance(choice, CandidateChoice) else choice
            if not isinstance(selection, str) or all(row["url"] != selection for row in items):
                return ReadSlice({"status": "skipped", "reason": "invalid_choice"})
            if any(item["url"] == selection and item.get("subtitle_catalog") == "empty" for item in items):
                return ReadSlice({"selection": selection, "no_public_track": True}, resume_after=0)
            return ReadSlice({"selection": selection}, resume_after=0)
        seen = await asyncio.to_thread(self.store.completed_exploration_videos, plan["bot"])
        result = await discover_videos(plan["topic"], seen)
        if not await authorize():
            raise PermissionError("Exploration grant changed")
        if not result.get("items"):
            return ReadSlice(result, failed=result.get("status") == "unavailable")
        items = await self._filter_exploration_candidates(lease, result["items"])
        if not items:
            return ReadSlice({"status": "skipped", "reason": "no_new_candidate"})
        return ReadSlice({"candidates": items}, resume_after=0)

    def _private_exploration_allowed(self, plan, principal):
        if not plan.get("deliver_on_complete"):
            return bool(plan.get("seed"))
        delivery = self.store.recommendation_plans(principal).get(principal)
        return (delivery is not None and delivery["config"].get("channel", "here") in
                {"here", "qq", "lark", "bilibili_dm"})

    @staticmethod
    def _compact_exploration(evidence):
        if evidence.get("origin") != "bot_exploration" or not isinstance(evidence.get("text"), str):
            return evidence
        return {**evidence, "text": evidence["text"][:1200]}

    @staticmethod
    def _summary_material(result):
        evidence = {key: value for key, value in result.items() if key != "subtitle_resume"}
        if len(json.dumps(evidence, ensure_ascii=False, allow_nan=False)) <= 11000:
            return evidence
        keep = ("source", "authentication", "status", "origin", "reading_mode", "text",
                "description", "coverage", "vision", "collected_at")
        material = {name: evidence[name] for name in keep if name in evidence}
        material["metadata"] = {key: value for key, value in result.get("metadata", {}).items()
                                if key in {"title", "author", "duration_seconds", "part_count"}}
        return material

    @staticmethod
    async def _summarize_segments(checkpoint, scope, summarize, authorize):
        """One bounded model call per queue lease; compact recursively before final synthesis."""
        result = checkpoint["summary_evidence"]
        progress = checkpoint.get("summary_segments") or {}
        text = progress.get("text", result.get("text"))
        if not isinstance(text, str) or len(text) <= 4400:
            return None, OwnerReadTasks._summary_material(result)
        start = progress.get("offset", 0)
        stop = min(start + 4400, len(text))
        material = {
            "source": result["source"], "authentication": result.get("authentication"),
            "status": "partial", "origin": result.get("origin"),
            "metadata": {key: value for key, value in result.get("metadata", {}).items()
                         if key in {"title", "author", "duration_seconds"}},
            "reading_mode": result.get("reading_mode"), "text": text[start:stop],
            "coverage": "只概括本段实际内容。",
        }
        segment_scope = SessionScope(scope.instance, scope.principal, scope.conversation,
                                     f"{scope.task}:segment:{progress.get('level', 0)}:{start}")
        summary = await summarize(segment_scope, material, authorize)
        if not await authorize():
            raise PermissionError("Owner external read grant changed")
        if summary.get("status") != "generated" or not isinstance(summary.get("text"), str) or not summary["text"].strip():
            return ReadSlice({**OwnerReadTasks._compact_exploration(result), "summary": summary}), None
        shortened = [*progress.get("summaries", ()), summary["text"][:420]]
        if stop < len(text):
            return ReadSlice({**checkpoint, "summary_segments": {**progress, "offset": stop,
                                                                   "summaries": shortened}}, resume_after=0), None
        combined = "\n".join(shortened)
        if len(combined) > 4400:
            return ReadSlice({**checkpoint, "summary_segments": {
                "text": combined, "level": progress.get("level", 0) + 1,
            }}, resume_after=0), None
        return None, OwnerReadTasks._summary_material({**result, "text": combined})

    async def _filter_exploration_candidates(self, lease, items):
        bot = lease.payload["exploration"]["bot"]
        principal = lease.payload.get("principal")
        candidates = [
            (item, reference.url)
            for item in items
            if (type(views := item.get("views")) is not int or views >= MIN_EXPLORATION_VIDEO_VIEWS)
            and (reference := bilibili_read.resolve(item["url"]))
        ]
        seen = await asyncio.to_thread(self.store.exploration_seen_sources, bot, principal,
                                       tuple(url for _, url in candidates))
        return [item for item, url in candidates if url not in seen]

    async def _owner_candidate_slice(self, lease, checkpoint, authorize):
        plan = lease.payload["exploration"]
        limit = min(plan.get("videos_per_run", DEFAULT_EXPLORATION_VIDEOS), MAX_EXPLORATION_VIDEOS)
        if "candidates" in checkpoint or "readable_candidates" in checkpoint:
            lanes = [(plan["topic"], checkpoint.get("candidates", checkpoint.get("readable_candidates", ())))]
        else:
            topics = (plan.get("topics") or [plan["topic"]])[:limit]
            lanes = checkpoint.get("topic_candidates", [])
            if len(lanes) < len(topics):
                topic = topics[len(lanes)]
                result = await search_videos(topic)
                if not await authorize():
                    raise PermissionError("Exploration grant changed")
                if result.get("status") == "unavailable":
                    return ReadSlice(result, failed=True)
                lanes = [*lanes, [topic, result.get("items", [])]]
                if len(lanes) < len(topics):
                    return ReadSlice({"topic_candidates": lanes}, resume_after=0)
        candidates = {}
        remaining = deque()
        delivered = await asyncio.to_thread(self.store.recommendation_exclusions, lease.payload["principal"])
        for topic, items in lanes:
            eligible = await self._filter_exploration_candidates(lease, items)
            eligible.sort(key=lambda item: bilibili_read.resolve(item["url"]).url in delivered)
            remaining.append((topic, iter(eligible)))
        while remaining and len(candidates) < limit:
            topic, items = remaining.popleft()
            for item in items:
                ref = bilibili_read.resolve(item["url"])
                if ref is None or ref.kind != "video" or ref.url in candidates:
                    continue
                candidates[ref.url] = (item.get("subtitle_catalog") == "empty", topic)
                remaining.append((topic, items))
                break
        if not candidates:
            return ReadSlice({"status": "skipped", "reason": "no_new_candidate"})
        return ReadSlice({"batch_selection": [[target, *detail] for target, detail in candidates.items()]},
                         resume_after=0)

    @staticmethod
    async def _read_private_recommendation_subtitles(target, public, part, authorize):
        from fat_fish.integrations.bili_chat_video import read_video_subtitle_part, video_overview
        from fat_fish.memory.experience import sensitive_information

        reference = bilibili_read.resolve(target)
        if reference is None or reference.kind != "video" or reference.url != target:
            return None
        try:
            async with asyncio.timeout(25):
                if part:
                    reading = await read_video_subtitle_part(
                        reference, part, account_reads=True, authorize=authorize, include_incomplete=True,
                        public_attempt={"subtitle_read": public.get("subtitle_read", "unavailable")},
                    )
                    if reading.get("authentication") != "verified_bot":
                        return None
                    track = reading.get("subtitles")
                else:
                    document, _ = await video_overview(target, account_reads=True, authorize=authorize, public=public)
                    source = document.get("source")
                    if (document.get("authentication") != "verified_bot"
                            or document.get("status") not in {"partial", "complete"}
                            or not isinstance(source, dict) or source.get("url") != target
                            or source.get("native_id") != reference.native_id or source.get("kind") != "video"):
                        return None
                    track = document.get("subtitles")
        except (OSError, ValueError):
            return None
        if not isinstance(track, dict) or not isinstance(track.get("sample"), list):
            return None
        lines = []
        for cue in track["sample"][:400]:
            raw = cue.get("text") if isinstance(cue, dict) else None
            if isinstance(raw, str) and raw.strip() and not sensitive_information(raw):
                lines.append(" ".join(raw.split())[:100])
        excerpt = "\n".join(lines)
        if len(lines) > PRIVATE_RECOMMENDATION_SUBTITLE_LINES or len(excerpt) > PRIVATE_RECOMMENDATION_SUBTITLE_CHARS:
            # Keep every cue for short videos. Sample longer tracks across their timeline,
            # with adjacent cues so the model can follow each scene's dialogue.
            groups = 6
            group_size = min((len(lines) + groups - 1) // groups, PRIVATE_RECOMMENDATION_SUBTITLE_LINES // groups)
            starts = [index * (len(lines) - group_size) // (groups - 1) for index in range(groups)]
            indexes = sorted({index for start in starts for index in range(start, start + group_size)})
            line_budget = min(100, (PRIVATE_RECOMMENDATION_SUBTITLE_CHARS + 1) // len(indexes) - 1)
            excerpt = "\n".join(lines[index][:line_budget] for index in indexes)
        return ({"subtitles": excerpt, "basis": "肥鱼助手登录后取得的首分 P 字幕片段"} if excerpt else None)

    def recoverable_discovery_replies(self):
        for task, namespace, seed in self.store.pending_discovery_replies():
            message = self._source_message(seed)
            principal = seed["principal"]
            if message.conversation.kind is ChatKind.PRIVATE and namespace == self.namespace(message, principal):
                yield task, message, principal

    def _enqueue(self, message, principal, target, *, priority=2, discovery_origin=None, **options):
        return self.store.submit(
            self.namespace(message, principal), message.event_id,
            {"room": message.conversation.storage_key, "sender": message.sender.subject,
             "message": message.message_id, "principal": principal, "target": target,
             "platform_account": self._platform_account(), **options},
            priority=priority, expires=self.store.clock() + 1800, discovery_origin=discovery_origin,
        )

    async def _autonomous_reply_slice(self, lease, message, scope, authorize):
        from fat_fish.external_platform.bili_reply_candidates import (
            mention_admission_rejection, read_mention_context, read_reply_candidates, read_reply_context, refresh_reply_actor,
            verified_public_reply_source,
        )

        seed = lease.payload
        revision = seed["reply_auto_revision"]
        watch = seed.get("reply_watch")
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
            if not (authorize() and self.store.authorizes_effect(lease) and watch is None):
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
                intent, reason = await self._classify_reply_mention(message, active_proof, may_reply)
                if reason and (reason != "mention_classification_unavailable" or not direct_context):
                    return ReadSlice({"status": "skipped", "reason": reason})
                if intent is None:
                    intent = {"action": "ordinary"}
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
                    if self.lookup_public_card is not None:
                        context = await read_reply_context(seed["target"], active_proof, may_reply,
                                                           intent=intent, coords=coords, allow_fetch=allowed,
                                                           lookup_public_card=self.lookup_public_card)
                    else:
                        context = await read_mention_context(seed["target"], active_proof, may_reply,
                                                             intent=intent, coords=coords, allow_fetch=allowed)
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
                    context = await read_reply_context(seed["target"], active_proof, may_reply,
                                                       coords=coords, allow_fetch=allowed,
                                                       lookup_public_card=self.lookup_public_card)
                    return ReadSlice({**checkpoint, "mention_context": context}, resume_after=0)
                if checkpoint["mention_context"] is not None:
                    candidate = {**candidate, "context": checkpoint["mention_context"]}
            proposal = await run(scope, candidate, may_reply)
            if not proposal or not await may_reply():
                return ReadSlice({"status": "skipped"})
            return ReadSlice(self._draft_checkpoint(checkpoint, proposal=proposal), resume_after=0)
        if watch is not None and not await asyncio.to_thread(
            self.store.start_reply_watch_poll, lease, watch["bot"], watch["revision"],
        ):
            return ReadSlice({"status": "revoked"})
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
            if watch is not None and (candidate["published_at"] <= watch["since"] or
                    not await asyncio.to_thread(self.store.remember_watch_candidate, lease, watch["bot"],
                                                seed["target"], candidate["comment_id"])):
                continue
            return ReadSlice({"proof": proof}, resume_after=0)
        status = "skipped" if observed["status"] == "sampled" else observed["status"]
        return ReadSlice({"status": status, **({"skipped": skipped} if skipped else {})}, failed=status == "unavailable")

    def _engagement_revisions(self, owner, evidence):
        from fat_fish.external_platform.autonomous_comments import public_video_commentable

        options = {}
        if (self.card_indexed is not None and self.autonomous_comments is not None
                and not self.autonomous_comments.target_allowed(evidence.get("metadata", {}).get("author_id"))):
            return options
        if self.autonomous_likes is not None:
            revision = self.autonomous_likes.revision(owner, evidence)
            if revision is not None:
                options["like"] = revision
        if self.autonomous_favorites is not None:
            revision = self.autonomous_favorites.revision(owner, evidence)
            if revision is not None:
                options["favorite"] = revision
        coords = evidence.get("metadata", {}).get("comment_target") or {}
        if self.autonomous_comments is not None and (
                (coords.get("oid") and coords.get("type") in {11, 17}) or public_video_commentable(evidence)):
            revision = self.autonomous_comments.revision()
            if revision is not None:
                options["comment"] = revision
        return options

    async def _engagement_slice(self, lease, message, scope, authorize):
        seed = lease.payload
        checkpoint = lease.checkpoint
        evidence = checkpoint["engagement_evidence"]
        allowed = checkpoint["engagement_revisions"]
        owner = seed["principal"]

        def live():
            return authorize() and self.store.authorizes_effect(lease)

        async def current_actions():
            if not await asyncio.to_thread(live):
                return {}
            if self.card_indexed is not None and not await self.card_indexed(
                message, owner, evidence["source"]["url"], checkpoint.get("engagement_card"), exploration=True,
            ):
                return {}
            current = await asyncio.to_thread(self._engagement_revisions, owner, evidence)
            return {name: revision for name, revision in allowed.items() if current.get(name) == revision}

        if not (permitted := await current_actions()):
            return ReadSlice({**evidence, "interaction": {"state": "revoked"}})
        if proposal := checkpoint.get("engagement_proposal"):
            if self.public_text is not None and not checkpoint.get("chat_core_draft"):
                return ReadSlice({**evidence, "interaction": {"state": "proposal_superseded"}})
            action = proposal["action"]
            if action not in permitted:
                return ReadSlice({**evidence, "interaction": {"state": "revoked"}})
            revision = permitted[action]
            if action in {"like", "favorite"}:
                service = self.autonomous_likes if action == "like" else self.autonomous_favorites
                outcome = await service.submit(owner, lease.task_id, evidence, proposal["text"], revision, live)
                result = {**outcome, "state": outcome["status"]}
                result.pop("status")
            else:
                result = await self.autonomous_comments.submit(message, owner, lease.task_id, evidence, proposal["text"],
                                                               revision, live)
            return ReadSlice({**evidence, "interaction": {"action": action, **result}})
        run = getattr(self._public_writer(message), "suggest_engagement", None)
        if not callable(run):
            return ReadSlice({**evidence, "interaction": {"state": "skipped"}})

        async def may_propose():
            return bool(await current_actions())

        proposal = await run(scope, evidence, seed["exploration"]["topic"], tuple(permitted), may_propose)
        if (not isinstance(proposal, dict) or set(proposal) != {"action", "text"}
                or not isinstance(proposal["action"], str) or proposal["action"] not in permitted
                or not isinstance(proposal["text"], str) or proposal["action"] not in await current_actions()):
            return ReadSlice({**evidence, "interaction": {"state": "skipped"}})
        return ReadSlice(self._draft_checkpoint(checkpoint, engagement_proposal=proposal), resume_after=0)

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
            target = seed["target"] if "card_comment" in seed else checkpoint["suggest_comment"]["source"]["url"]
            card = seed.get("card_comment") or checkpoint["card_comment"]
            revision = seed.get("comment_revision") or checkpoint.get("revision")
            service = self.autonomous_comments

            async def comment_enabled():
                return (revision is not None and service is not None
                        and await asyncio.to_thread(service.revision) == revision)

            async def card_allows():
                return (await can_read() and await comment_enabled() and self.card_indexed is not None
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
            evidence = lease.checkpoint["experience_evidence"]
            outcome = (await self.memory_handoff(message, seed["principal"], lease.task_id, evidence, can_read)
                       if self.memory_handoff is not None else "disabled")
            if not await can_read():
                raise PermissionError("Exploration memory grant changed")
            evidence = {**evidence, "experience": outcome}
            if outcome in {"accepted", "duplicate"}:
                if not plan or plan.get("kind") != "owner":
                    await self._learn_from_reading(evidence, read_granted)
            if evidence.get("authentication") == "anonymous":
                target = evidence.get("source", {}).get("url")
                if (not lease.checkpoint.get("skip_top_level_comment")
                        and outcome in {"accepted", "duplicate"} and target and self.card_indexed is not None
                        and self.autonomous_comments is not None
                        and await asyncio.to_thread(self.autonomous_comments.target_allowed,
                                                    evidence.get("metadata", {}).get("author_id"))):
                    revision = await asyncio.to_thread(self.autonomous_comments.revision)
                    if revision is not None:
                        card = sha256(key("bot-exploration", lease.task_id, target).encode()).hexdigest()
                        return ReadSlice({"card_comment": card, "suggest_comment": evidence,
                                          "revision": revision}, resume_after=0)
                if (self.card_indexed is not None and outcome in {"accepted", "duplicate"} and target
                        and callable(getattr(public_writer, "suggest_engagement", None))):
                    actions = await asyncio.to_thread(self._engagement_revisions, seed["principal"], evidence)
                    actions.pop("comment", None)
                    if actions:
                        card = sha256(key("bot-exploration", lease.task_id, target).encode()).hexdigest()
                        return ReadSlice({"engagement_evidence": evidence, "engagement_revisions": actions,
                                          "engagement_card": card}, resume_after=0)
                if self.card_indexed is None and callable(getattr(public_writer, "suggest_engagement", None)):
                    actions = await asyncio.to_thread(self._engagement_revisions, seed["principal"], evidence)
                    if lease.checkpoint.get("skip_top_level_comment"):
                        actions.pop("comment", None)
                    if actions:
                        return ReadSlice({"engagement_evidence": evidence, "engagement_revisions": actions},
                                         resume_after=0)
                elif (self.card_indexed is None and self.autonomous_comments is not None
                      and not lease.checkpoint.get("skip_top_level_comment")):
                    revision = await asyncio.to_thread(self.autonomous_comments.revision)
                    if revision is not None:
                        return ReadSlice({"suggest_comment": evidence, "revision": revision}, resume_after=0)
            return ReadSlice(self._compact_exploration(evidence))
        if "summary_evidence" in checkpoint or "recommendation_evidence" in checkpoint:
            skip_top_level_comment = False
            if "recommendation_evidence" in checkpoint:
                evidence = checkpoint["recommendation_evidence"]
                if (plan and plan.get("kind") == "owner" and plan.get("deliver_on_complete")
                        and self.recommendations is not None
                        and await asyncio.to_thread(self.store.authorizes_effect, lease)):
                    render = getattr(public_writer, "suggest_recommendation", None) if self.public_text is not None else None
                    if callable(render) and "recommendation_draft" not in checkpoint:
                        from fat_fish.tasks.recommendations import _fresh_video_candidate

                        candidate = _fresh_video_candidate(evidence, allow_private=True)
                        if candidate is not None:
                            plans = await asyncio.to_thread(self.store.recommendation_plans, seed["principal"])
                            delivery = plans.get(seed["principal"])
                            private = delivery is not None and delivery["config"].get("channel", "here") in {
                                "here", "qq", "lark", "bilibili_dm",
                            }

                            def private_delivery_current():
                                active = self.store.recommendation_plans(seed["principal"]).get(seed["principal"])
                                return (active == delivery and active["config"].get("bot") == plan["bot"]
                                        and active["config"].get("expires", 0) > self.store.clock()
                                        and self.store.authorizes_effect(lease))

                            async def can_render():
                                return await can_read() and (
                                    not private or await asyncio.to_thread(private_delivery_current)
                                )

                            if not await can_render():
                                raise PermissionError("Recommendation grant changed")
                            if candidate.get("private_evidence") and not private:
                                candidate = None
                            private_options = {}
                            if private and evidence.get("status") == "partial" and "subtitle_parts" not in evidence:
                                excerpt = await self._read_private_recommendation_subtitles(
                                    candidate["target"], evidence, checkpoint.get("recommendation_subtitle_part"), can_render,
                                )
                                if not await can_render():
                                    raise PermissionError("Private recommendation grant changed")
                                if excerpt:
                                    private_options["private_evidence"] = excerpt
                            draft = (await render(session_scope, candidate, can_render, private=private, **private_options)
                                     if candidate is not None else None)
                            if not await can_render():
                                raise PermissionError("Owner external read grant changed")
                            return ReadSlice({**checkpoint, "recommendation_draft": draft,
                                              "private_persona_plan_revision": delivery["revision"] if private and draft else None},
                                             resume_after=0)
                    draft = checkpoint.get("recommendation_draft") or checkpoint.get("prepared_recommendation_intro")
                    queued = await asyncio.to_thread(self.recommendations.enqueue_exploration_candidate,
                                            message, seed["principal"], lease.task_id, evidence,
                                            interest_revision=plan["revision"], exploration_revision=plan.get("schedule"),
                                            message_text=draft,
                                            private_persona_plan_revision=checkpoint.get("private_persona_plan_revision"))
                    if isinstance(queued, str):
                        skip_top_level_comment = (await asyncio.to_thread(self.store.recommendation_channel, queued)
                                                  == "bilibili_mention")
                    if queued and evidence.get("status") == "partial" and await can_read():
                        from fat_fish.tasks.recommendations import _natural_recommendation_text

                        if preview := _natural_recommendation_text(draft):
                            # This result is visible only in the originating owner's task scope.
                            # Keep it out of the public evidence used by memory and engagement.
                            return ReadSlice(self._compact_exploration({**evidence, "recommendation_preview": preview}))
            else:
                result = checkpoint["summary_evidence"]
                private = result.get("authentication") == "verified_bot" and (
                    plan is not None and await asyncio.to_thread(self._private_exploration_allowed, plan, seed["principal"])
                )
                if not permits_summary_evidence(result) and not private:
                    return ReadSlice({**result, "summary": {"status": "unavailable", "reason": "public_evidence_unverified"}})
                scope = SessionScope(session_scope.instance, session_scope.principal, session_scope.conversation,
                                     lease.task_id + ":summary") if plan else session_scope
                assess = (plan and plan.get("kind") == "owner" and plan.get("deliver_on_complete")
                          and self.recommendations is not None and (result.get("source") or {}).get("kind") == "video")
                options = {}
                if assess:
                    options["assess_recommendation"] = True
                    if not plan.get("seed"):
                        _, topics = await asyncio.to_thread(self._exploration_interests, "owner",
                                                            plan["bot"], seed["principal"])
                        if topics:
                            options.update(recommendation_topic=plan.get("topic"), recommendation_topics=topics)
                        else:
                            assess = False
                            options["assess_recommendation"] = False
                summarize = (getattr(public_writer, "summarize_private", None) if private
                             else getattr(self.summarizer, "summarize", None))
                if callable(summarize):
                    pending, material = await self._summarize_segments(checkpoint, scope, summarize, can_read)
                    if pending is not None:
                        return pending
                    summary = await summarize(scope, material, can_read, **options)
                else:
                    summary = {"status": "unavailable", "reason": "runtime_disabled"}
                if not await can_read():
                    raise PermissionError("Owner external read grant changed")
                evidence = {**result, "summary": summary}
                if assess and summary.get("recommendation_eligible") is True:
                    intro = summary.get("recommendation_text")
                    evidence["summary"] = {key: value for key, value in summary.items() if key != "recommendation_text"}
                    progress = {"recommendation_evidence": evidence, "prepared_recommendation_intro": intro}
                    if part := checkpoint.get("recommendation_subtitle_part"):
                        progress["recommendation_subtitle_part"] = part
                    return ReadSlice(progress, resume_after=0)
            if (plan and evidence.get("status") == "complete"
                    and (evidence.get("reading_mode") not in {"public_subtitles", "account_subtitles"}
                         or evidence["summary"].get("status") == "generated")
                    and any(service is not None for service in
                            (self.memory_handoff, self.autonomous_comments, self.autonomous_likes, self.autonomous_favorites))):
                return ReadSlice({"experience_evidence": evidence, "skip_top_level_comment": skip_top_level_comment},
                                 resume_after=0)
            return ReadSlice(self._compact_exploration(evidence))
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
