"""Recipient-bound recommendations from existing Bot reading cards."""
import asyncio
from datetime import datetime, time
import os
import re
from zoneinfo import ZoneInfo

from fat_fish.communication.model import Capability, NotSubmitted, Outgoing, key
from fat_fish.integrations.bilibili_read import resolve
from fat_fish.tasks.executor import ReadSlice


async def deliver_recommendation(store, memory, recipient, bot, topics, authorize, deliver, *, day=None):
    runtime = memory.runtime
    if runtime is None:
        return "empty"
    if not await asyncio.to_thread(authorize):
        raise PermissionError("Recommendation grant changed")
    excluded = await asyncio.to_thread(store.recommendation_exclusions, recipient)
    candidates = await memory.recommend_read_experiences(bot, topics, excluded_targets=excluded)
    for target, title, evidence in candidates:
        if not await asyncio.to_thread(authorize):
            raise PermissionError("Recommendation grant changed")
        if not await runtime.evidence_active((evidence,)):
            continue
        claim = (recipient, target) if day is None else (recipient, target, day)
        token = await asyncio.to_thread(store.claim_recommendation, *claim)
        if token is None:
            continue
        async def allowed():
            return await asyncio.to_thread(authorize) and await runtime.evidence_active((evidence,))

        if not await allowed():
            await asyncio.to_thread(store.settle_recommendation, recipient, target, token, submitted=False)
            raise PermissionError("Recommendation evidence is no longer deliverable")
        lines = [f"已读内容推荐 · {title}"]
        if synopsis := getattr(evidence, "synopsis", None):
            reference = resolve(target)
            if reference and reference.kind == "video":
                lines.append("内容概括（依据公开字幕）：" + synopsis)
            else:
                lines.append("内容概括：" + synopsis)
        lines.extend((target, "分享这条：/bili share <渠道>"))
        receipt = "\n".join(lines)
        status = await deliver(receipt, token, allowed, evidence, runtime)
        if status in {"submitted", "not_submitted"}:
            proof = {"bot": bot, "memory_id": evidence.memory_id, "event_id": evidence.event_id,
                     "revision": evidence.revision, "card_id": evidence.card_id,
                     "card_version": evidence.card_version}
            await asyncio.to_thread(store.settle_recommendation, recipient, target, token,
                                    submitted=status == "submitted", share_evidence=proof)
        return status
    return "empty"


class ScheduledRecommendations:
    def __init__(self, tasks, memory, authorized):
        self.tasks = tasks
        self.store = tasks.store
        self.memory = memory
        self.authorized = authorized

    def configure(self, message, recipient, args):
        if message.conversation.provider.platform not in {"qq", "lark"}:
            raise ValueError("Scheduled recommendation needs a QQ or Lark conversation")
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
            if len(args) != 5 or args[0] != "on":
                raise ValueError("Invalid recommendation schedule")
            _, timezone, starts, stops, expiration = args
            zone = ZoneInfo(timezone)
            if (not all(re.fullmatch(r"[0-9]{2}:[0-9]{2}", value) for value in (starts, stops))
                    or time.fromisoformat(starts) >= time.fromisoformat(stops)):
                raise ValueError("Invalid recommendation window")
            expires = datetime.fromisoformat(expiration)
            now = self.store.clock()
            bot = os.getenv("FFA_BILI_BOT_UID")
            if expires.tzinfo is None or not now < expires.timestamp() <= now + 31 * 86400 or not bot:
                raise ValueError("Invalid recommendation lifetime or Bot")
            config = {"room": message.conversation.storage_key, "sender": message.sender.subject,
                      "timezone": zone.key, "starts": starts, "stops": stops,
                      "expires": expires.timestamp(), "bot": bot}
            self.store.set_recommendation_plan(recipient, config,
                                               authorize=lambda: current() and self.authorized(runtime, message, recipient))
        return self.store.recommendation_plans(recipient).get(recipient)

    def _window(self, config):
        local = datetime.fromtimestamp(self.store.clock(), ZoneInfo(config["timezone"]))
        start = datetime.combine(local.date(), time.fromisoformat(config["starts"]), local.tzinfo).timestamp()
        end = datetime.combine(local.date(), time.fromisoformat(config["stops"]), local.tzinfo).timestamp()
        stop = min(end, config["expires"])
        return local.date().isoformat(), start <= self.store.clock() < stop, stop

    def enqueue(self):
        for recipient, plan in self.store.recommendation_plans().items():
            config = plan["config"]
            day, active, stop = self._window(config)
            if not active or config["bot"] != os.getenv("FFA_BILI_BOT_UID"):
                continue
            seed = {"room": config["room"], "sender": config["sender"],
                    "message": key("recommendation", recipient, day, plan["revision"]), "principal": recipient,
                    "recommendation": {"day": day, "revision": plan["revision"], "bot": config["bot"]}}
            message = self.tasks._source_message(seed)
            if self.authorized(self.tasks.runtime(), message, recipient) and stop > self.store.clock():
                self.store.submit(self.tasks.namespace(message, recipient), seed["message"], seed,
                                  priority=3, expires=stop)

    async def run(self, lease):
        seed = lease.payload
        message = self.tasks._source_message(seed)
        runtime = self.tasks.runtime()
        recipient, spec = seed["principal"], seed["recommendation"]
        room = message.conversation
        bot, day = spec["bot"], spec["day"]

        def current():
            plan = self.store.recommendation_plans(recipient).get(recipient)
            if plan is None or plan["revision"] != spec["revision"] or os.getenv("FFA_BILI_BOT_UID") != bot:
                return False
            config = plan["config"]
            actual_day, active, _ = self._window(config)
            return (active and day == actual_day and config["room"] == room.storage_key
                    and config["sender"] == message.sender.subject and config["bot"] == bot
                    and self.store.authorizes_effect(lease) and self.authorized(runtime, message, recipient))

        def snapshot():
            from fat_fish.persona.chat_settings import ChatSettings

            return ChatSettings.external_interest_snapshot(
                self.tasks.settings(), "user", recipient, purpose="recommendation")

        def route_current():
            slot = runtime.connections.get(room.provider)
            observed = getattr(slot.provider, "observed_private_rooms", None) if slot else None
            return (slot is not None and slot.enabled and slot.provider.bot == room.bot
                    and Capability.PUSH in slot.provider.capabilities
                    and runtime.identities.principal_id(message.sender) == recipient
                    and callable(observed) and room in observed(message.sender))

        if not await asyncio.to_thread(current):
            return ReadSlice({"status": "revoked"})
        if await asyncio.to_thread(self.store.recommendation_day_reserved, recipient, day):
            return ReadSlice({"status": "quota_reserved"})
        revision, topics = await asyncio.to_thread(snapshot)
        if not topics or not await asyncio.to_thread(route_current) or not await runtime.ready_for_push(room):
            return ReadSlice({"status": "waiting"}, resume_after=120)

        def authorize():
            return current() and route_current() and snapshot() == (revision, topics)

        async def deliver(receipt, token, allowed, evidence, memory):
            operation = "bili-recommendation:" + token

            def recheck():
                return authorize() and memory.evidence_active_now((evidence,))

            try:
                sent = await runtime.send(message.sender, room, Outgoing(receipt), operation,
                                          proactive=True, recheck=recheck)
            except (LookupError, NotSubmitted, PermissionError, ValueError):
                state = await asyncio.to_thread(runtime.outbound_state, room, operation)
                return "unknown" if state in {"processing", "unknown"} else "not_submitted"
            except OSError:
                return "unknown"
            return "submitted" if sent else "unknown"

        try:
            status = await deliver_recommendation(self.store, self.memory, recipient, bot, topics, authorize, deliver,
                                                  day=day)
        except PermissionError:
            return ReadSlice({"status": "revoked"})
        return ReadSlice({"status": status}, resume_after=120 if status in {"empty", "not_submitted"} else None)
