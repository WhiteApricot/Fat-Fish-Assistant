"""Owner-initiated Bilibili reads using the durable task queue."""

import asyncio
from datetime import datetime, time as daytime
import json
import os
import re
from zoneinfo import ZoneInfo

from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId, key
from fat_fish.core.identity import Role
from fat_fish.external_platform.dsh_evidence import permits_summary_evidence
from fat_fish.integrations import bilibili_read
from fat_fish.external_platform.dsh_sessions import SessionScope
from fat_fish.external_platform.bili_search import (
    MAX_SEARCH_PAGE, discover_videos, public_query, related_videos, search_videos,
)
from fat_fish.persona.chat_settings import ChatSettings, feature_enabled
from fat_fish.tasks.executor import ReadExecutor, ReadSlice
from fat_fish.tasks.reply_watch import enqueue_reply_watch, reply_watch_current
from fat_fish.tasks.scheduler import ReadScheduler
from fat_fish.tasks.store import TaskStore


class OwnerReadTasks:
    def __init__(self, path, runtime, settings, *, summarizer=None, memory_handoff=None, maintenance=None,
                 autonomous_comments=None, autonomous_likes=None, autonomous_favorites=None, vision_provider=None,
                 dm_revision=None):
        self.store = TaskStore(path)
        self.runtime = runtime
        self.settings = settings
        self.vision_provider = vision_provider
        self.dm_revision = dm_revision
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
                           needs_dsh=self._slice_uses_dsh)
        self.scheduler = ReadScheduler(
            ReadExecutor(self.store, self._slice, timeout=45, prepare_runtime=prepare_runtime, **budgets),
            enqueue_due=self.enqueue_due, maintenance=maintenance,
        )

    @staticmethod
    def _slice_uses_dsh(seed, checkpoint):
        if not checkpoint:
            return False
        if "reply_auto_revision" in seed:
            if "proof" not in checkpoint or "proposal" in checkpoint:
                return False
            candidate = checkpoint["proof"].get("candidate", {})
            return candidate.get("trigger") != "verified_mention" or "mention_context" in checkpoint
        if "exploration" in seed and "engagement_evidence" in checkpoint:
            return not checkpoint.get("engagement_proposal")
        return ("summary_evidence" in checkpoint or "suggest_comment" in checkpoint
                or ("exploration" in seed and "candidates" in checkpoint))

    @property
    def exploration_configured(self):
        return callable(getattr(self.summarizer, "choose", None))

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
        current = self.runtime().authorize(message)
        return (message.conversation.kind is ChatKind.PRIVATE and current is not None
                and current.role == Role.OWNER and current.principal_id == principal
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
            if revision is None or not callable(getattr(self.summarizer, "suggest_reply", None)):
                raise ValueError("Autonomous replies need an enabled interaction grant and DSH")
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
        from fat_fish.external_platform.bili_creator_activity import creator_space_uid

        if not self.authorized(message, principal):
            raise PermissionError("Creator reading is disabled")
        if uid := creator_space_uid(reference):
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

    def _verified_media_part(self, message, principal, parent):
        status = self.status(message, principal, parent)
        result = status["result"] if status and status["state"] == "succeeded" else None
        source = result.get("source", {}) if result else {}
        metadata = result.get("metadata", {}) if result else {}
        pages = metadata.get("parts")
        duration = metadata.get("duration_seconds")
        if (source.get("kind") != "video"
                or not isinstance(pages, list) or len(pages) != 1 or type(duration) is not int
                or not 1 <= duration <= 90 or not isinstance(pages[0], dict)
                or pages[0].get("number") != 1 or not pages[0].get("cid")):
            raise ValueError("Media needs a verified short, single-part video")
        return source["url"], {"cid": pages[0]["cid"], "duration": duration}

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

    def submit_video_vision(self, message, principal, parent):
        from fat_fish.external_platform.bili_video_vision import vision_config

        config = vision_config()
        if not config or not callable(self.vision_provider):
            raise ValueError("External vision is not configured")
        target, part = self._verified_media_part(message, principal, parent)
        return self._enqueue(message, principal, target, vision_analysis={**part, "config": config})

    def submit_exploration(self, message, principal, target=None):
        if not self.authorized(message, principal):
            raise PermissionError("Owner external reading is disabled")
        bot = os.getenv("FFA_BILI_BOT_UID")
        revision, topics = ChatSettings.external_interest_snapshot(self.settings(), "bot", bot, purpose="exploration")
        if not bot or not topics or not self.exploration_configured:
            raise ValueError("Bot exploration needs explicitly enabled topics and DSH")
        topic = public_query(topics[int(message.event_id[:8], 16) % len(topics)])
        exploration = {"bot": bot, "revision": revision, "topic": topic}
        if target is not None:
            ref = bilibili_read.resolve(target)
            if ref is None or ref.kind not in {"dynamic", "video"}:
                raise ValueError("Unsupported public exploration seed")
            exploration["seed"] = ref.url
        return self._enqueue(message, principal, None, priority=3, exploration=exploration)


    def configure_schedule(self, message, principal, args):
        bot = os.getenv("FFA_BILI_BOT_UID")
        if not bot:
            raise ValueError("Bot UID required")
        authorize = lambda: self.authorized(message, principal, require_web=False)
        if not authorize():
            raise PermissionError("Owner exploration schedule is unavailable")
        if not args:
            return self.store.plan(bot)
        if args == ("off",):
            self.store.save_plan(bot, None, authorize=authorize)
            return self.store.plan(bot)
        if len(args) != 5 or args[0] != "on":
            raise ValueError("Invalid exploration schedule")
        if not self.exploration_configured:
            raise ValueError("DSH exploration runtime is not configured")
        _, tz_name, starts, stops, expiration = args
        zone = ZoneInfo(tz_name)
        if any(not re.fullmatch(r"[0-9]{2}:[0-9]{2}", value) for value in (starts, stops)):
            raise ValueError("Invalid schedule window")
        start = daytime.fromisoformat(starts)
        stop = daytime.fromisoformat(stops)
        expires = datetime.fromisoformat(expiration)
        if expires.tzinfo is None or expires.timestamp() <= self.store.clock() or start >= stop:
            raise ValueError("Invalid schedule lifetime")
        revision, topics = ChatSettings.external_interest_snapshot(self.settings(), "bot", bot, purpose="exploration")
        if not topics:
            raise ValueError("No active Bot topics")
        for topic in topics:
            public_query(topic)
        config = {"room": message.conversation.storage_key, "sender": message.sender.subject,
                  "principal": principal, "topics_revision": revision, "timezone": zone.key,
                  "starts": starts, "stops": stops, "expires": expires.timestamp()}
        self.store.save_plan(bot, config, authorize=authorize)
        return self.store.plan(bot)

    def enqueue_due(self):
        self.enqueue_due_exploration()
        enqueue_reply_watch(self)
        if self.daily_summary is not None:
            self.daily_summary.enqueue()
        if self.recommendations is not None:
            self.recommendations.enqueue()

    def enqueue_due_exploration(self):
        bot = os.getenv("FFA_BILI_BOT_UID")
        if not bot or not self.exploration_configured:
            return False
        plan = self.store.plan(bot)
        if plan is None or not plan["enabled"]:
            return False
        now = self.store.clock()
        config = plan["config"]
        local = datetime.fromtimestamp(now, ZoneInfo(config["timezone"]))
        if not config["starts"] <= local.strftime("%H:%M") < config["stops"] or now >= config["expires"]:
            return False
        revision, topics = ChatSettings.external_interest_snapshot(self.settings(), "bot", bot, purpose="exploration")
        if revision != config["topics_revision"] or not topics:
            return False
        date = local.date()
        topic = public_query(topics[date.toordinal() % len(topics)])
        seed = {"room": config["room"], "sender": config["sender"], "principal": config["principal"],
                "message": f"exploration-{bot}-{date}", "target": None,
                "platform_account": self._platform_account(),
                "exploration": {"bot": bot, "revision": revision, "topic": topic, "schedule": plan["revision"]}}
        message = self._source_message(seed)
        if not self.authorized(message, config["principal"]):
            return False
        window_end = datetime.combine(date, daytime.fromisoformat(config["stops"]), local.tzinfo).timestamp()
        return self.store.admit_exploration_day(bot, plan["revision"], date.isoformat(),
                                                self.namespace(message, config["principal"]), seed,
                                                min(now + 1800, window_end, config["expires"]))

    @staticmethod
    def _source_message(seed):
        platform, instance, bot, kind, peer, thread = json.loads(seed["room"])
        address = ProviderId(platform, instance)
        room = Conversation(address, bot, ChatKind(kind), peer, thread)
        return MessageEvent(room, Account(address, seed["sender"]), seed["message"], 0, "")

    def _exploration_live(self, plan):
        revision, topics = ChatSettings.external_interest_snapshot(
            self.settings(), "bot", plan["bot"], purpose="exploration")
        if "schedule" in plan:
            current = self.store.plan(plan["bot"])
            if not current or not current["enabled"] or current["revision"] != plan["schedule"]:
                return False
        return (plan["bot"] == os.getenv("FFA_BILI_BOT_UID") and revision == plan["revision"]
                and plan["topic"] in topics)

    async def _explore_subtitle_parts(self, progress, authorize):
        base = progress["base"]
        collected = progress["collected"]
        reference = bilibili_read.resolve(base["source"]["url"])
        if reference is None or reference.kind != "video":
            raise ValueError("Invalid subtitle source")
        parts = base["metadata"]["parts"]
        cooldown = False
        if len(collected) < len(parts):
            part = parts[len(collected)]
            result = await bilibili_read.read_public_video_subtitle_part(reference, part)
            if not await authorize():
                raise PermissionError("Exploration grant changed")
            evidence = {"number": part["number"], "cid": part["cid"],
                        "state": result["subtitle_read"]}
            if result["subtitle_read"] == "complete":
                track = result["subtitles"]
                evidence.update(language=track["language"], start_seconds=track["coverage_start_seconds"],
                                end_seconds=track["coverage_end_seconds"], text=result["text"])
            collected = [*collected, evidence]
            cooldown = result["subtitle_read"] == "cooldown"
            if not cooldown:
                return ReadSlice({"subtitle_parts_pending": {"base": base, "collected": collected}}, resume_after=0)
        else:
            current = json.loads(await bilibili_read.read_target(reference.url, public_only=True))
            if not await authorize():
                raise PermissionError("Exploration grant changed")
            fields = ("aid", "parts", "part_count", "duration_seconds")
            if (current.get("source") != base["source"] or current.get("authentication") != "anonymous"
                    or any(current.get("metadata", {}).get(field) != base["metadata"][field] for field in fields)):
                return ReadSlice({"source": base["source"], "status": "unavailable",
                                  "subtitle_read": "source_unverified"}, failed=True)

        read_parts = [{name: value for name, value in part.items() if name != "text"} for part in collected]
        if cooldown:
            read_parts.extend({"number": part["number"], "cid": part["cid"], "state": "not_attempted"}
                              for part in parts[len(collected):])
        document = {**base, "origin": "bot_exploration", "subtitle_parts": read_parts, "text": "",
                    "subtitle_read": "incomplete",
                    "coverage": "仅依据下列分 P 的已取得公开字幕。未核验画面、音频、评论或弹幕。"}
        included = 0
        for part, projected in zip(collected, read_parts):
            if part["state"] != "complete":
                continue
            text = f'{document["text"]}\nP{part["number"]}：\n{part["text"]}'.lstrip()
            if len(json.dumps({**document, "text": text}, ensure_ascii=False, allow_nan=False)) > 11_800:
                projected["state"] = "over_summary_budget"
                continue
            document["text"] = text
            included += 1
        if included == len(parts):
            document.update(status="complete", subtitle_read="complete", reading_mode="public_subtitles",
                            coverage=f"完成全部 {included} 个分 P 的公开字幕阅读。未核验画面、音频、评论或弹幕。")
        return ReadSlice({"summary_evidence": document}, resume_after=0)

    async def _explore_slice(self, lease, scope, authorize):
        plan = lease.payload["exploration"]
        checkpoint = lease.checkpoint or {}
        if not await authorize():
            raise PermissionError("Exploration grant changed")
        if "subtitle_parts_pending" in checkpoint:
            return await self._explore_subtitle_parts(checkpoint["subtitle_parts_pending"], authorize)
        selection = checkpoint.get("selection") or plan.get("seed")
        if selection:
            reference = bilibili_read.resolve(selection)
            if reference is None or reference.kind not in {"video", "dynamic"}:
                raise ValueError("Invalid selected candidate")
            options = {"read_subtitles": True} if reference.kind == "video" else {}
            evidence = json.loads(await bilibili_read.read_target(reference.url, include_comments=True,
                                                                 public_only=True, **options))
            if not await authorize():
                raise PermissionError("Exploration grant changed")
            if evidence.get("status") in {"partial", "complete"} and permits_summary_evidence(evidence):
                if reference.kind == "video" and evidence.get("subtitle_read") == "sequential":
                    return ReadSlice({"subtitle_parts_pending": {"base": evidence, "collected": []}}, resume_after=0)
                return ReadSlice({"summary_evidence": {**evidence, "origin": "bot_exploration"}}, resume_after=0)
            return ReadSlice(evidence, failed=True)
        if "candidates" in checkpoint:
            items = checkpoint["candidates"]
            if not callable(getattr(self.summarizer, "choose", None)):
                return ReadSlice({"status": "skipped", "reason": "runtime_unavailable"})
            selection = await self.summarizer.choose(scope, plan["topic"], items, authorize)
            if not await authorize():
                raise PermissionError("Exploration grant changed")
            if selection is None or all(row["url"] != selection for row in items):
                return ReadSlice({"status": "skipped", "reason": "no_suitable_candidate"})
            return ReadSlice({"selection": selection}, resume_after=0)
        seen = await asyncio.to_thread(self.store.completed_exploration_videos, plan["bot"])
        result = await discover_videos(plan["topic"], seen)
        if not await authorize():
            raise PermissionError("Exploration grant changed")
        if not result.get("items"):
            return ReadSlice(result, failed=result.get("status") == "unavailable")
        return ReadSlice({"candidates": result["items"]}, resume_after=0)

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
            mention_actor_allowed, mention_requests_context, read_mention_context, read_reply_candidates,
        )

        seed = lease.payload
        revision = seed["reply_auto_revision"]
        watch = seed.get("reply_watch")
        service = self.autonomous_comments
        run = getattr(self.summarizer, "suggest_reply", None)
        checkpoint = lease.checkpoint or {}
        active_proof = checkpoint.get("proof")
        policy_db = self.store.path.with_name("ffa-external-policy.db")

        def peer_may_read(proof):
            candidate = proof.get("candidate", {})
            return (candidate.get("trigger") != "verified_mention" or (
                mention_requests_context(candidate)
                and mention_actor_allowed(self.runtime(), policy_db, os.getenv("FFA_BILI_BOT_UID"), proof)))

        def allowed():
            return (authorize() and self.store.authorizes_effect(lease)
                    and (watch is None or reply_watch_current(self, watch))
                    and (active_proof is None or peer_may_read(active_proof)))

        async def may_reply():
            return (service is not None and await asyncio.to_thread(allowed) and
                    await asyncio.to_thread(service.revision) == revision)

        if not callable(run) or not await may_reply():
            return ReadSlice({"status": "revoked"})
        coords = seed["reply_candidates"]
        if "proposal" in checkpoint:
            result = await service.submit_reply(message, seed["principal"], seed["target"], coords,
                                                checkpoint["proof"], checkpoint["proposal"], revision, allowed)
            return ReadSlice(result)
        if active_proof is not None:
            candidate = active_proof["candidate"]
            if candidate.get("trigger") == "verified_mention":
                if "mention_context" not in checkpoint:
                    context = await read_mention_context(seed["target"], active_proof, may_reply,
                                                         coords=coords, allow_fetch=allowed)
                    if context is None or not await may_reply():
                        return ReadSlice({"status": "skipped", "reason": "mention_evidence_unavailable"})
                    if not context.get("text"):
                        return ReadSlice({"status": "skipped", **context})
                    return ReadSlice({"proof": active_proof, "mention_context": context}, resume_after=0)
                candidate = {**candidate, "context": checkpoint["mention_context"]}
            proposal = await run(scope, candidate, may_reply)
            if not proposal or not await may_reply():
                return ReadSlice({"status": "skipped"})
            return ReadSlice({"proof": active_proof, "proposal": proposal}, resume_after=0)
        if watch is not None and not await asyncio.to_thread(
            self.store.start_reply_watch_poll, lease, watch["bot"], watch["revision"],
        ):
            return ReadSlice({"status": "revoked"})
        if not await may_reply():
            return ReadSlice({"status": "revoked"})
        observed = await read_reply_candidates(seed["target"], **coords, include_proof=True)
        if not await may_reply():
            return ReadSlice({"status": "revoked"})
        for proof in observed.get("proofs", ()):
            candidate = proof["candidate"]
            if candidate["truncated"] or not await asyncio.to_thread(peer_may_read, proof):
                continue
            if watch is not None and (candidate["published_at"] <= watch["since"] or
                    not await asyncio.to_thread(self.store.remember_watch_candidate, lease, watch["bot"],
                                                seed["target"], candidate["comment_id"])):
                continue
            return ReadSlice({"proof": proof}, resume_after=0)
        status = "skipped" if observed["status"] == "sampled" else observed["status"]
        return ReadSlice({"status": status}, failed=status == "unavailable")

    def _engagement_revisions(self, owner, evidence):
        from fat_fish.external_platform.autonomous_comments import public_video_commentable

        options = {}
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
            current = await asyncio.to_thread(self._engagement_revisions, owner, evidence)
            return {name: revision for name, revision in allowed.items() if current.get(name) == revision}

        if not (permitted := await current_actions()):
            return ReadSlice({**evidence, "interaction": {"state": "revoked"}})
        if proposal := checkpoint.get("engagement_proposal"):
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
        run = getattr(self.summarizer, "suggest_engagement", None)
        if not callable(run):
            return ReadSlice({**evidence, "interaction": {"state": "skipped"}})

        async def may_propose():
            return bool(await current_actions())

        proposal = await run(scope, evidence, seed["exploration"]["topic"], tuple(permitted), may_propose)
        if (not isinstance(proposal, dict) or set(proposal) != {"action", "text"}
                or not isinstance(proposal["action"], str) or proposal["action"] not in permitted
                or not isinstance(proposal["text"], str) or proposal["action"] not in await current_actions()):
            return ReadSlice({**evidence, "interaction": {"state": "skipped"}})
        return ReadSlice({**checkpoint, "engagement_proposal": proposal}, resume_after=0)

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
            revision = seed.get("dm_revision")
            return (self._account_current(seed) and self.authorized(message, seed["principal"])
                    and (revision is None or self.dm_revision is not None
                         and self.dm_revision(message, seed["principal"]) == revision)
                    and (not plan or self._exploration_live(plan)))

        async def can_read():
            return await asyncio.to_thread(read_granted)

        if not await can_read():
            raise PermissionError("Owner external read grant changed")
        session_scope = SessionScope(key(address.platform, address.instance, self._platform_account()), seed["principal"],
                                     room.storage_key, lease.task_id)
        if "reply_auto_revision" in seed:
            return await self._autonomous_reply_slice(lease, message, session_scope, read_granted)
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
            run = getattr(self.summarizer, "suggest_comment", None)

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
            return ReadSlice({"evidence": evidence, "comment_proposal": proposal,
                              "revision": checkpoint["revision"]}, resume_after=0)
        if lease.checkpoint and "experience_evidence" in lease.checkpoint:
            evidence = lease.checkpoint["experience_evidence"]
            outcome = (await self.memory_handoff(message, seed["principal"], lease.task_id, evidence, can_read)
                       if self.memory_handoff is not None else "disabled")
            if not await can_read():
                raise PermissionError("Exploration memory grant changed")
            evidence = {**evidence, "experience": outcome}
            if evidence.get("authentication") == "anonymous":
                if callable(getattr(self.summarizer, "suggest_engagement", None)):
                    actions = await asyncio.to_thread(self._engagement_revisions, seed["principal"], evidence)
                    if actions:
                        return ReadSlice({"engagement_evidence": evidence, "engagement_revisions": actions},
                                         resume_after=0)
                elif self.autonomous_comments is not None:
                    revision = await asyncio.to_thread(self.autonomous_comments.revision)
                    if revision is not None:
                        return ReadSlice({"suggest_comment": evidence, "revision": revision}, resume_after=0)
            return ReadSlice(evidence)
        if lease.checkpoint and "summary_evidence" in lease.checkpoint:
            result = lease.checkpoint["summary_evidence"]
            if not permits_summary_evidence(result):
                return ReadSlice({**result, "summary": {"status": "unavailable", "reason": "public_evidence_unverified"}})
            scope = SessionScope(session_scope.instance, session_scope.principal, session_scope.conversation,
                                 lease.task_id + ":summary") if plan else session_scope
            summary = (await self.summarizer.summarize(scope, result, can_read)
                       if self.summarizer is not None else {"status": "unavailable", "reason": "runtime_disabled"})
            if not await can_read():
                raise PermissionError("Owner external read grant changed")
            evidence = {**result, "summary": summary}
            if (plan and evidence.get("status") == "complete"
                    and (result.get("reading_mode") != "public_subtitles" or summary.get("status") == "generated")
                    and any(service is not None for service in
                            (self.memory_handoff, self.autonomous_comments, self.autonomous_likes, self.autonomous_favorites))):
                return ReadSlice({"experience_evidence": evidence}, resume_after=0)
            return ReadSlice(evidence)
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
            result = await read_creator_activity(anchor["id"], source_name=anchor["name"])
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
        elif frames := seed.get("frames"):
            from fat_fish.external_platform.bili_media import read_video_frames

            result = await read_video_frames(seed["target"], **frames)
        else:
            reference = bilibili_read.resolve(seed["target"])
            options = {"owner_dynamic": True} if reference and reference.kind == "dynamic" else {}
            result = json.loads(await bilibili_read.read_target(seed["target"], include_comments=True, **options))
        if not await can_read():
            raise PermissionError("Owner external read grant changed")
        if (self.summarizer is not None and not any(key in seed for key in (
                "comments", "thread", "subtitles", "search", "related", "frames", "creator", "creator_from_source", "reply_candidates",
                "favorite_state", "audio_transcription", "vision_analysis"))
                and result.get("status") in {"partial", "complete"}
                and permits_summary_evidence(result)):
            return ReadSlice({"summary_evidence": result}, resume_after=0)
        return ReadSlice(result, failed=result.get("status") == "unavailable")

    def status(self, message, principal, task_id):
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
