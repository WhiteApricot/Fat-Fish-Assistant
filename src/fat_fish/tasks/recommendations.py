"""Recipient-bound recommendations from public video evidence and reading cards."""
import asyncio
from datetime import datetime, time
from hashlib import sha256
import os
import re
from zoneinfo import ZoneInfo

from fat_fish.external_platform.authorization_expiry import parse_expiry
from fat_fish.communication.model import Capability, ChatKind, NotSubmitted, Outgoing, key
from fat_fish.external_platform.bili_dm_reply import whale_private_send_delay
from fat_fish.external_platform.bili_plain_text import bili_join_chat_lines, bili_plain_text
from fat_fish.external_platform.policy import Channel
from fat_fish.external_platform.share import ShareDispatch
from fat_fish.integrations.bilibili_read import resolve
from fat_fish.memory.experience import contains_secret
from fat_fish.tasks.executor import ReadSlice
from fat_fish.tasks.scheduler import PLAN_POLL_INTERVAL_SECONDS


_BILI_CHANNELS = {Channel.BILIBILI_DM.value, Channel.BILIBILI_MENTION.value}
_CHANNELS = {"here", *(item.value for item in Channel)}
_PRIVATE_PERSONA_CHANNELS = {"here", Channel.QQ.value, Channel.LARK.value, Channel.BILIBILI_DM.value}
_TIMED_GRACE_SECONDS = 300
_EXPLORATION_DELIVERY_SECONDS = 120
_EXPLORATION_DM_DELIVERY_SECONDS = 15 * 60
_MAX_EXACT_SETTINGS_INTEGER = (1 << 53) - 1
_FRESH_MESSAGE_UNITS = 125


def recommendation_evidence(bot, evidence):
    return {"bot": bot, "memory_id": evidence.memory_id, "event_id": evidence.event_id,
            "revision": evidence.revision, "card_id": evidence.card_id, "card_version": evidence.card_version}


def _clip(text, units):
    encoded = " ".join(text.split()).encode("utf-16-le", errors="ignore")
    if len(encoded) <= 2 * units:
        return encoded.decode("utf-16-le")
    return encoded[:2 * (units - 1)].decode("utf-16-le", errors="ignore").rstrip() + "…"


def _bounded_dm_text(receipt, target, synopsis):
    lines = [_clip(receipt.partition("\n")[0], 95)]
    if synopsis:
        lines.append(_clip(synopsis, 145))
    return "\n".join((*lines, target))


def _natural_recommendation_text(value):
    if not isinstance(value, str) or len(value) > 1000 or contains_secret(value):
        return ""
    text = bili_join_chat_lines(value)
    if re.search(r"(?:https?://|www\.|b23\.tv/)", text, re.I):
        return ""
    if re.match(r"^(?:【系统】|B 站视频推荐|推荐理由|内容概括|覆盖限制|来源[：:])", text):
        return ""
    clipped = _clip(text, _FRESH_MESSAGE_UNITS)
    if clipped != text and len(text) <= 130:
        # A valid model draft can exceed the sending budget, especially with emoji.
        ends = list(re.finditer(r"[。！？!?]+[”’」』）]*", clipped[:-1]))
        if ends and ends[-1].end() >= len(clipped) // 2:
            return clipped[:ends[-1].end()]
    return clipped


def _fresh_recommendation_text(candidate):
    if draft := candidate.get("message_text"):
        return draft
    title = re.sub(r"(?:https?://|www\.|b23\.tv/)\S+", "", candidate["title"], flags=re.I).strip()
    title = f"《{_clip(title, 65)}》" if title else "这条视频"
    return f"{title}可能合你胃口。"


def _canonical_video(target):
    reference = resolve(target)
    return reference is not None and reference.kind == "video" and reference.url == target


def _fresh_video_candidate(evidence, *, allow_private=False):
    source, metadata, summary = (evidence.get(field) for field in ("source", "metadata", "summary"))
    auth = evidence.get("authentication")
    private = auth == "verified_bot" and evidence.get("reading_mode") == "account_subtitles"
    if ((auth != "anonymous" and not (allow_private and private)) or evidence.get("origin") != "bot_exploration"
            or evidence.get("status") not in {"partial", "complete"}
            or not all(isinstance(item, dict) for item in (source, metadata, summary))
            or summary.get("status") != "generated" or summary.get("recommendation_eligible") is not True):
        return None
    target = source.get("url")
    reference = resolve(target) if isinstance(target, str) else None
    if (not reference or reference.url != target or reference.kind != "video"
            or source.get("kind") != "video" or source.get("native_id") != reference.native_id):
        return None
    title, synopsis = metadata.get("title"), summary.get("text")
    if not all(isinstance(text, str) and text.strip() and not contains_secret(text) for text in (title, synopsis)):
        return None
    sources = []
    if summary.get("recommendation_title_basis") is True:
        sources.append("标题")
    elif private:
        sources.append("字幕" if evidence["status"] == "complete" else "部分字幕")
    elif evidence.get("reading_mode") == "public_subtitles" and evidence["status"] == "complete":
        sources.append("公开字幕")
    elif evidence.get("reading_mode") == "public_visual_main" and evidence["status"] == "complete":
        sources.append("画面")
    else:
        if evidence.get("text"):
            sources.append("部分字幕")
        if evidence.get("description"):
            sources.append("简介")
        for field, name in (("comments", "评论样本"), ("danmaku", "弹幕样本")):
            sample = evidence.get(field)
            if isinstance(sample, dict) and sample.get("items"):
                sources.append(name)
    if not sources:
        return None
    return {"target": target, "title": " ".join(title.split())[:100],
            "synopsis": " ".join(bili_plain_text(synopsis).split())[:360],
            "basis": "、".join(sources), **({"private_evidence": True} if private else {})}


async def _deliver_fresh_video(store, recipient, candidate, authorize, deliver, *, day, quota):
    target = candidate["target"]
    if target in await asyncio.to_thread(store.recommendation_exclusions, recipient):
        return "already_recommended"
    if not await asyncio.to_thread(authorize):
        raise PermissionError("Recommendation grant changed")
    token = await asyncio.to_thread(store.claim_recommendation, recipient, target, day, quota=quota)
    if token is None:
        return "quota_reserved"

    async def allowed():
        return await asyncio.to_thread(authorize)

    receipt = f"{_fresh_recommendation_text(candidate)}\n{target}"
    status = await deliver(receipt, token, allowed, None, None) if await allowed() else "not_submitted"
    if status in {"submitted", "not_submitted"}:
        await asyncio.to_thread(store.settle_recommendation, recipient, target, token,
                                submitted=status == "submitted")
    return status


async def deliver_recommendation(store, memory, recipient, bot, topics, authorize, deliver, *, day=None,
                                 quota=1, slot_start=None, target_allowed=None, required_card=None):
    runtime = memory.runtime
    if runtime is None:
        return "empty"
    if not await asyncio.to_thread(authorize):
        raise PermissionError("Recommendation grant changed")
    excluded = await asyncio.to_thread(store.recommendation_exclusions, recipient)
    if required_card and required_card[0] in excluded:
        return "already_recommended"
    options = {} if required_card is None else {"required_card": required_card}
    candidates = await memory.recommend_read_experiences(bot, topics, excluded_targets=excluded, **options)
    # Only private delivery may fall back to FFA's shared video summaries.
    shared = not candidates and target_allowed is None and required_card is None
    if shared:
        candidates = await memory.recommend_read_experiences(bot, topics, excluded_targets=excluded,
                                                            shared_readings=True)
    for target, title, evidence in candidates:
        if (target_allowed is not None and not target_allowed(target)
                or required_card is not None and (target, evidence.event_id) != required_card):
            continue
        if not await asyncio.to_thread(authorize):
            raise PermissionError("Recommendation grant changed")
        if not await runtime.evidence_active((evidence,)):
            continue
        if day is None:
            token = await asyncio.to_thread(store.claim_recommendation, recipient, target)
        else:
            token = await asyncio.to_thread(store.claim_recommendation, recipient, target, day,
                                            quota=quota, slot_start=slot_start)
        if token is None:
            continue
        async def allowed():
            return await asyncio.to_thread(authorize) and await runtime.evidence_active((evidence,))

        if not await allowed():
            await asyncio.to_thread(store.settle_recommendation, recipient, target, token, submitted=False)
            raise PermissionError("Recommendation evidence is no longer deliverable")
        lines = [f"你可能会喜欢《{title}》。"]
        if synopsis := getattr(evidence, "synopsis", None):
            lines.append(synopsis)
        lines.append(target)
        if not shared:
            lines.append("分享这条：/bili share <渠道>")
        receipt = "\n".join(lines)
        status = await deliver(receipt, token, allowed, evidence, runtime)
        if status in {"submitted", "not_submitted"}:
            await asyncio.to_thread(store.settle_recommendation, recipient, target, token,
                                    submitted=status == "submitted", share_evidence=None if shared else recommendation_evidence(bot, evidence))
        return status
    return "empty"


class ScheduledRecommendations:
    def __init__(self, tasks, memory, authorized, *, dispatch_external=None):
        self.tasks = tasks
        self.store = tasks.store
        self.memory = memory
        self.authorized = authorized
        self.dispatch_external = dispatch_external
        self._bili_dm_dispatch_lock = asyncio.Lock()

    def configure(self, message, recipient, args):
        source = message.conversation
        if (source.provider.platform not in {"qq", "lark"} or source.kind is not ChatKind.PRIVATE
                or message.sender.subject != source.peer):
            raise ValueError("Scheduled recommendation needs the recipient's own QQ or Lark private conversation")
        runtime = self.tasks.runtime()

        def current():
            admission = runtime.authorize(message)
            return admission is not None and admission.principal_id == recipient

        if not current():
            raise PermissionError("Recommendation recipient changed")
        if args == ("off",):
            self.store.set_recommendation_plan(recipient, None, authorize=current)
        elif args == ("status",):
            return self.store.recommendation_plans(recipient).get(recipient)
        else:
            if 5 <= len(args) <= 7 and args[0] == "on":
                _, timezone, starts, stops, expiration, *options = args
                from fat_fish.tasks.activity_window import validate_window
                validate_window(starts, stops)
                cadence = {"starts": starts, "stops": stops}
            elif 4 <= len(args) <= 6 and args[0] == "at":
                _, timezone, at, expiration, *options = args
                if not re.fullmatch(r"[0-9]{2}:[0-9]{2}", at):
                    raise ValueError("Invalid recommendation time")
                time.fromisoformat(at)
                cadence = {"at": at}
            else:
                raise ValueError("Invalid recommendation schedule")
            channel = options.pop(0) if options and options[0] in _CHANNELS else "here"
            limit = options[0] if options else "1"
            if len(options) > 1:
                raise ValueError("Invalid recommendation send limit")
            config = self.delivery_plan(message, recipient, zone=ZoneInfo(timezone),
                                        expires=parse_expiry(expiration, self.store.clock(), max_days=31),
                                        cadence=cadence, channel=channel, limit=limit)
            self.store.set_recommendation_plan(recipient, config,
                                               authorize=lambda: current() and self.authorized(runtime, message, recipient))
        return self.store.recommendation_plans(recipient).get(recipient)

    def delivery_plan(self, message, recipient, *, zone, expires, cadence, channel, limit):
        source = message.conversation
        if (source.provider.platform not in {"qq", "lark"} or source.kind is not ChatKind.PRIVATE
                or message.sender.subject != source.peer):
            raise ValueError("Recommendation needs the recipient's own QQ or Lark private conversation")
        if not re.fullmatch(r"[0-9]+", limit):
            raise ValueError("Invalid recommendation send limit")
        digits = limit.lstrip("0")
        if not 1 <= len(digits) <= 16 or (quota := int(digits)) > _MAX_EXACT_SETTINGS_INTEGER:
            raise ValueError("Invalid recommendation quota")
        if channel not in _CHANNELS or (channel in _BILI_CHANNELS and self.dispatch_external is None):
            raise ValueError("Selected recommendation channel is unavailable")
        runtime = self.tasks.runtime()
        if not self.authorized(runtime, message, recipient):
            raise PermissionError("Recommendation recipient lacks an active grant")
        bot = os.getenv("FFA_BILI_BOT_UID")
        if not bot:
            raise ValueError("Bot UID required")
        config = {"room": source.storage_key, "sender": message.sender.subject,
                  "timezone": zone.key, "channel": channel, "quota": quota, **cadence,
                  "expires": expires, "bot": bot}
        if channel in {"qq", "lark"} and channel != source.provider.platform:
            account, destination = ShareDispatch(runtime, self.store).observed_messaging_route(
                recipient, Channel(channel), source)
            config.update(delivery_room=destination.storage_key, delivery_sender=account.subject)
        return config

    def _window(self, config):
        from fat_fish.tasks.activity_window import window
        now = self.store.clock()
        local = datetime.fromtimestamp(now, ZoneInfo(config["timezone"]))
        day = local.date().isoformat()
        if at := config.get("at"):
            wall = datetime.combine(local.date(), time.fromisoformat(at))
            start = wall.replace(tzinfo=local.tzinfo, fold=0).timestamp()
            if datetime.fromtimestamp(start, local.tzinfo).replace(tzinfo=None) != wall:
                return day, False, now, 0, now  # DST skipped this local minute.
            end = start + _TIMED_GRACE_SECONDS
        else:
            start, end = window(local, config["starts"], config["stops"])
        stop = min(end, config["expires"])
        if not start <= now < stop:
            return day, False, stop, 0, start
        # The configured quota is enforced by the ledger. Legacy clock-based
        # delivery needs slots long enough for the periodic scheduler to see.
        slots = min(config.get("quota", 1), max(1, int((end - start) // PLAN_POLL_INTERVAL_SECONDS)))
        span = (end - start) / slots
        slot = min(slots - 1, int((now - start) / span))
        slot_start = start + slot * span
        return day, True, min(start + (slot + 1) * span, stop), slot, slot_start

    @staticmethod
    def _delivery(config):
        return (config.get("channel", "here"), config.get("delivery_room", config["room"]),
                config.get("delivery_sender", config["sender"]))

    def enqueue(self):
        for recipient, plan in self.store.recommendation_plans().items():
            config = plan["config"]
            if config.get("trigger") == "exploration":
                continue
            day, active, stop, slot, slot_start = self._window(config)
            if not active or config["bot"] != os.getenv("FFA_BILI_BOT_UID"):
                continue
            quota = config.get("quota", 1)
            channel, delivery_room, delivery_sender = self._delivery(config)
            dedupe = ("recommendation", recipient, day, plan["revision"])
            recommendation = {"day": day, "revision": plan["revision"], "bot": config["bot"],
                              "channel": channel, "room": delivery_room, "sender": delivery_sender}
            if quota > 1:
                dedupe += (slot,)
                recommendation.update(slot=slot, quota=quota, slot_start=slot_start)
            seed = {"room": config["room"], "sender": config["sender"],
                    "message": key(*dedupe), "principal": recipient, "recommendation": recommendation}
            message = self.tasks._source_message(seed)
            if self.authorized(self.tasks.runtime(), message, recipient) and stop > self.store.clock():
                self.store.submit(self.tasks.namespace(message, recipient), seed["message"], seed,
                                  priority=3, expires=stop)

    def enqueue_exploration(self, message, recipient, task_id, evidence, *,
                            interest_revision=None, exploration_revision=None):
        """Queue the just-read video while its public card is being indexed."""
        target = evidence.get("source", {}).get("url")
        if (evidence.get("status") != "complete" or evidence.get("authentication") != "anonymous"
                or evidence.get("reading_mode") != "public_subtitles"
                or not isinstance(target, str) or not _canonical_video(target)):
            return None
        event = sha256(key("bot-exploration", task_id, target).encode()).hexdigest()
        return self._enqueue_exploration(message, recipient, task_id, {"required_card": [target, event]},
                                         interest_revision=interest_revision, exploration_revision=exploration_revision)

    def enqueue_exploration_candidate(self, message, recipient, task_id, evidence, *,
                                      interest_revision, exploration_revision, message_text=None,
                                      private_persona_plan_revision=None):
        """Queue an explicitly qualified video without marking a partial reading as complete."""
        candidate = _fresh_video_candidate(evidence, allow_private=True)
        if candidate is None or interest_revision is None or not candidate["synopsis"]:
            return None
        if draft := _natural_recommendation_text(message_text):
            candidate["message_text"] = draft
            if private_persona_plan_revision is not None:
                candidate["selected_persona"] = True
        return self._enqueue_exploration(message, recipient, task_id, {"fresh_video": candidate},
                                         interest_revision=interest_revision, exploration_revision=exploration_revision,
                                         private_persona_plan_revision=private_persona_plan_revision)

    def _enqueue_exploration(self, message, recipient, task_id, source_detail, *,
                             interest_revision, exploration_revision, private_persona_plan_revision=None):
        plan = self.store.recommendation_plans(recipient).get(recipient)
        if plan is None:
            return None
        config, now = plan["config"], self.store.clock()
        bot = os.getenv("FFA_BILI_BOT_UID")
        if (not bot or config["bot"] != bot or config["expires"] <= now
                or not self.authorized(self.tasks.runtime(), message, recipient)):
            return None
        if config.get("trigger") == "exploration":
            owner_plan = self.store.plan(bot, kind="owner")
            if (not owner_plan or not owner_plan["enabled"]
                    or owner_plan["revision"] != config.get("owner_schedule_revision")
                    or owner_plan["config"].get("principal") != recipient
                    or (exploration_revision is not None and exploration_revision != owner_plan["revision"])):
                return None
        from fat_fish.persona.chat_settings import ChatSettings

        current_interest_revision, topics = ChatSettings.external_interest_snapshot(
            self.tasks.settings(), "user", recipient, purpose="recommendation")
        if not topics or (interest_revision is not None and interest_revision != current_interest_revision):
            return None
        day = datetime.fromtimestamp(now, ZoneInfo(config["timezone"])).date().isoformat()
        channel, delivery_room, delivery_sender = self._delivery(config)
        target = source_detail.get("fresh_video", {}).get("target")
        if target and (target in self.store.recommendation_exclusions(recipient)
                       or self.store.recommendation_day_reserved(recipient, day, quota=config.get("quota", 1))):
            return None
        if (source_detail.get("fresh_video", {}).get("private_evidence") is True
                and channel not in _PRIVATE_PERSONA_CHANNELS):
            return None
        if private_persona_plan_revision is not None and (
                type(private_persona_plan_revision) is not int or plan["revision"] != private_persona_plan_revision
                or channel not in _PRIVATE_PERSONA_CHANNELS):
            return None
        trigger = key("exploration-recommendation", recipient, task_id)
        detail = {"day": day, "revision": plan["revision"], "bot": bot, "quota": config.get("quota", 1),
                  "channel": channel, "room": delivery_room, "sender": delivery_sender,
                  "owner_interest_revision": current_interest_revision, **source_detail}
        if exploration_revision is not None:
            detail["owner_exploration_revision"] = exploration_revision
        seed = {"room": config["room"], "sender": config["sender"], "message": trigger,
                "principal": recipient, "recommendation": detail}
        source = self.tasks._source_message(seed)
        if not self.authorized(self.tasks.runtime(), source, recipient):
            return None
        delivery_seconds = (_EXPLORATION_DM_DELIVERY_SECONDS if channel == Channel.BILIBILI_DM.value
                            else _EXPLORATION_DELIVERY_SECONDS)
        return self.store.submit(self.tasks.namespace(source, recipient), trigger, seed,
                                 priority=2, expires=min(config["expires"], now + delivery_seconds))

    async def run(self, lease):
        if lease.payload["recommendation"].get("channel") != Channel.BILIBILI_DM.value:
            return await self._run(lease)
        if self._bili_dm_dispatch_lock.locked():
            return ReadSlice({"status": "waiting", "reason": "正在发送上一条 B 站私信。"}, resume_after=5)
        async with self._bili_dm_dispatch_lock:
            return await self._run(lease)

    async def _run(self, lease):
        seed = lease.payload
        message = self.tasks._source_message(seed)
        runtime = self.tasks.runtime()
        recipient, spec = seed["principal"], seed["recommendation"]
        source = message.conversation
        bot, day = spec["bot"], spec["day"]
        channel = spec.get("channel", "here")
        quota, slot_start = spec.get("quota", 1), spec.get("slot_start")
        required_card = tuple(spec["required_card"]) if "required_card" in spec else None
        candidate = spec.get("fresh_video")
        if candidate is not None and (
                required_card is not None or not _canonical_video(candidate["target"])
                or (candidate.get("selected_persona") is True or candidate.get("private_evidence") is True)
                and channel not in _PRIVATE_PERSONA_CHANNELS):
            return ReadSlice({"status": "revoked"})
        delivery = self.tasks._source_message({
            "room": spec.get("room", seed["room"]), "sender": spec.get("sender", seed["sender"]),
            "message": seed["message"],
        })
        room = delivery.conversation
        if (channel not in _CHANNELS or room.kind is not ChatKind.PRIVATE or room.peer != delivery.sender.subject
                or (channel in {"qq", "lark"} and room.provider.platform != channel)):
            return ReadSlice({"status": "revoked"})

        def current():
            plan = self.store.recommendation_plans(recipient).get(recipient)
            if plan is None or plan["revision"] != spec["revision"] or os.getenv("FFA_BILI_BOT_UID") != bot:
                return False
            config = plan["config"]
            if required_card is None and candidate is None:
                if config.get("trigger") == "exploration":
                    return False
                actual_day, active, _, active_slot, active_start = self._window(config)
            else:
                interest_revision, interests = snapshot()
                if not interests or spec.get("owner_interest_revision") != interest_revision:
                    return False
                scheduled_revision = spec.get("owner_exploration_revision")
                if config.get("trigger") == "exploration":
                    pair_revision = config.get("owner_schedule_revision")
                    if not pair_revision or (scheduled_revision is not None and scheduled_revision != pair_revision):
                        return False
                    scheduled_revision = pair_revision
                if scheduled_revision is not None:
                    exploration = self.store.plan(bot, kind="owner")
                    if (not exploration or not exploration["enabled"]
                            or exploration["revision"] != scheduled_revision
                            or exploration["config"].get("principal") != recipient):
                        return False
                now = self.store.clock()
                actual_day = datetime.fromtimestamp(now, ZoneInfo(config["timezone"])).date().isoformat()
                active, active_slot, active_start = now < config["expires"], 0, None
            return (active and day == actual_day and config["room"] == source.storage_key
                    and config["sender"] == message.sender.subject and config["bot"] == bot
                    and config.get("quota", 1) == quota and active_slot == spec.get("slot", 0)
                    and (slot_start is None or active_start == slot_start)
                    and self._delivery(config) == (channel, room.storage_key, delivery.sender.subject)
                    and self.store.authorizes_effect(lease) and self.authorized(runtime, message, recipient))

        def snapshot():
            from fat_fish.persona.chat_settings import ChatSettings

            return ChatSettings.external_interest_snapshot(
                self.tasks.settings(), "user", recipient, purpose="recommendation")

        def route_current(*, require_observed=True):
            slot = runtime.connections.get(room.provider)
            observed = getattr(slot.provider, "observed_private_rooms", None) if slot else None
            admission = runtime.authorize(delivery)
            return (slot is not None and slot.enabled and slot.provider.bot == room.bot
                    and Capability.PUSH in slot.provider.capabilities
                    and runtime.identities.principal_id(delivery.sender) == recipient
                    and admission is not None and admission.principal_id == recipient
                    and (not require_observed or callable(observed) and room in observed(delivery.sender)))

        async def ready():
            if not await asyncio.to_thread(route_current, require_observed=False) or not await runtime.ready_for_push(room):
                return False
            if not await asyncio.to_thread(route_current):
                # A directly authorized schedule retains the exact private route across a normal restart.
                slot = runtime.connections[room.provider]
                observe = getattr(slot.provider, "observe", None)
                if observe is None:
                    return False
                refresh = getattr(slot.provider, "refresh_delivery_access", None)
                if refresh is not None:
                    await refresh(delivery.sender, room, runtime.identities)
                if not await asyncio.to_thread(lambda: current() and route_current(require_observed=False)):
                    return False
                observe(room, f"{room.provider.instance}:FriendMessage:{room.thread}")
            return await asyncio.to_thread(route_current)

        if not await asyncio.to_thread(current):
            return ReadSlice({"status": "revoked"})
        if await asyncio.to_thread(self.store.recommendation_day_reserved, recipient, day,
                                   quota=quota, slot_start=slot_start):
            return ReadSlice({"status": "quota_reserved"})
        if channel == Channel.BILIBILI_DM.value:
            try:
                delay = await asyncio.to_thread(whale_private_send_delay, self.store.clock())
            except (OSError, ValueError):
                return ReadSlice({"status": "waiting", "reason": "暂时无法核对 B 站私信的发送间隔。"},
                                 resume_after=30)
            if delay > 0:
                return ReadSlice({"status": "waiting", "reason": "正在等待 B 站私信的发送间隔。"},
                                 resume_after=max(1, delay))
        revision, topics = await asyncio.to_thread(snapshot)
        external = channel in _BILI_CHANNELS
        if external and self.dispatch_external is None:
            return ReadSlice({"status": "channel_unavailable"})
        try:
            if not topics or (not external and not await ready()):
                reason = "当前没有已启用的推荐兴趣。" if not topics else "所选私聊当前不可达。"
                return ReadSlice({"status": "waiting", "reason": reason}, resume_after=120)
        except (OSError, ValueError):
            return ReadSlice({"status": "waiting", "reason": "暂无法核验所选渠道的可用性。"}, resume_after=120)

        def authorize():
            return current() and (external or route_current()) and snapshot() == (revision, topics)

        delivery_reason = None

        async def deliver(receipt, token, allowed, evidence, memory):
            nonlocal delivery_reason
            operation = "bili-recommendation:" + token

            def recheck():
                return authorize() and (candidate is not None or memory.evidence_active_now((evidence,)))

            if external:
                if candidate is not None:
                    target = candidate["target"]
                    text = receipt
                    origin = {"bot": bot, "fresh_video": True}
                else:
                    target = evidence.source_ref
                    text = _bounded_dm_text(receipt, target, getattr(evidence, "synopsis", ""))
                    origin = recommendation_evidence(bot, evidence)
                if not target or not await allowed():
                    return "not_submitted"
                try:
                    staged = await asyncio.to_thread(
                        self.store.stage_scheduled_share, recipient, target, token, channel,
                        origin, delivery_text=text,
                    )
                except ValueError:
                    return "not_submitted"
                if not staged:
                    return "not_submitted"
                try:
                    status = await self.dispatch_external(runtime, message, recipient, token, channel, authorize=recheck)
                except NotSubmitted:
                    return "not_submitted"
                except (LookupError, OSError, ValueError):
                    return "unknown"
                if isinstance(status, tuple) and len(status) == 2:
                    status, reason = status
                    if isinstance(reason, str):
                        delivery_reason = reason[:180]
                return status if isinstance(status, str) and status in {
                    "submitted", "not_submitted", "unknown",
                } else "unknown"

            try:
                sent = await runtime.send(delivery.sender, room, Outgoing(receipt), operation,
                                          proactive=True, recheck=recheck)
            except (LookupError, NotSubmitted, PermissionError, ValueError):
                state = await asyncio.to_thread(runtime.outbound_state, room, operation)
                return "unknown" if state in {"processing", "unknown"} else "not_submitted"
            except OSError:
                return "unknown"
            return "submitted" if sent else "unknown"

        try:
            if candidate is not None:
                status = await _deliver_fresh_video(self.store, recipient, candidate, authorize, deliver,
                                                    day=day, quota=quota)
            else:
                status = await deliver_recommendation(self.store, self.memory, recipient, bot, topics, authorize,
                                                      deliver, day=day, quota=quota, slot_start=slot_start,
                                                      target_allowed=_canonical_video if external else None,
                                                      required_card=required_card)
        except PermissionError:
            return ReadSlice({"status": "revoked"})
        if delivery_reason is None:
            delivery_reason = {"empty": "没有符合兴趣且尚未推荐的已读内容。",
                               "not_submitted": "所选渠道在提交前不可用。",
                               "unknown": "平台回执待核验。"}.get(status)
        result = {"status": status}
        if delivery_reason:
            result["reason"] = delivery_reason
        delay = 5 if required_card and status == "empty" else 120
        return ReadSlice(result, resume_after=delay if status in {"empty", "not_submitted"} else None)
