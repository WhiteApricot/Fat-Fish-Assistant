"""Plan and dispatch authorized summaries from the Bot's completed public readings."""

import asyncio
import re
from datetime import date, datetime, time, timedelta
from hashlib import sha256
from zoneinfo import ZoneInfo

from fat_fish.communication.model import key
from fat_fish.external_platform.bili_plain_text import bili_plain_text
from fat_fish.integrations.bilibili_read import resolve
from fat_fish.memory.experience import sensitive_information
from fat_fish.tasks.executor import ReadSlice


class DailySummaries:
    def __init__(self, tasks, ledger, *, bot, owner, authorize, memory, publication, draft,
                 write_gap_seconds=lambda: 120):
        self.tasks = tasks
        self.ledger = ledger
        self.bot = bot
        self.owner = owner
        self.authorize = authorize
        self.memory = memory
        self.publication = publication
        self.draft = draft
        self.write_gap_seconds = write_gap_seconds

    @staticmethod
    def _window(policy, now):
        zone = ZoneInfo(policy["timezone"])
        date = datetime.fromtimestamp(now, zone).date()
        midnight = datetime.combine(date, time.min, zone).timestamp()
        next_day = datetime.combine(date + timedelta(days=1), time.min, zone).timestamp()
        schedule = policy["schedule"]
        clock = time.fromisoformat(schedule["starts"])
        starts = datetime.combine(date, clock, zone).timestamp()
        interval = schedule.get("interval_days", 1)
        if interval > 1:
            midnight = datetime.combine(date - timedelta(days=interval), clock, zone).timestamp()
        stops = (datetime.combine(date, time.fromisoformat(schedule["stops"]), zone).timestamp()
                 if schedule["stops"] else next_day)
        evidence_end = min(starts, now) if interval > 1 else min(next_day, now)
        return date, midnight, evidence_end, starts, min(stops, policy["expires"])

    def _current(self, owner, bot):
        if not owner or not bot or self.owner() != owner or self.bot() != bot:
            return None
        policy = self.ledger.daily_policy(owner)
        if not policy or not policy["enabled"] or not policy["schedule"] or policy["schedule"].get("account") != bot:
            return None
        now = self.ledger.clock()
        day, _, _, starts, stops = self._window(policy, now)
        schedule = policy["schedule"]
        interval = schedule.get("interval_days", 1)
        if interval > 1:
            offset = (day - date.fromisoformat(schedule["anchor"])).days
            if offset < 0 or offset % interval:
                return None
        if not starts <= now < stops or not self.authorize(owner, schedule):
            return None
        return policy, day, stops

    def enqueue(self):
        owner, bot = self.owner(), self.bot()
        current = self._current(owner, bot)
        if current is None or self.publication() is None:
            return False
        policy, day, stops = current
        namespace = key(policy["schedule"]["room"], owner)
        dedupe = key("bili-daily-summary", bot, day.isoformat(), policy["revision"])
        self.tasks.submit(namespace, dedupe, {
            "platform_account": key("bilibili", bot),
            "daily_summary": {"owner": owner, "account": bot, "day": day.isoformat(), "revision": policy["revision"]},
        }, priority=3, expires=stops)
        return True

    async def run(self, lease):
        seed = lease.payload["daily_summary"]
        owner, bot = seed["owner"], seed["account"]
        current = await asyncio.to_thread(self._current, owner, bot)
        service = await asyncio.to_thread(self.publication)
        if current is None or service is None or service.account != bot:
            return ReadSlice({"status": "skipped", "reason": "authorization_or_tool_unavailable"})
        policy, day, stops = current
        if day.isoformat() != seed["day"] or policy["revision"] != seed["revision"]:
            return ReadSlice({"status": "skipped", "reason": "authorization_changed"})

        def allowed():
            live = self._current(owner, bot)
            return (live is not None and live[0]["revision"] == seed["revision"] and live[1] == day
                    and not self.tasks.cancellation_requested(lease))

        def may_reconcile():
            return self.owner() == owner and self.bot() == bot and self.authorize(owner, policy["schedule"])

        prefix = "bili-daily-" + sha256(key(owner, bot, seed["day"]).encode()).hexdigest() + "-"
        attempts = await asyncio.to_thread(self.ledger.daily_attempts, owner, prefix)
        unresolved = await asyncio.to_thread(self.ledger.unresolved_daily, owner, bot)
        if unresolved:
            operation = unresolved["id"]
            if not unresolved["receipt"]:
                return ReadSlice({"status": "manual_review", "operation": operation, "reason": "receipt_id_unavailable"})
            retries = await asyncio.to_thread(self.ledger.reserve_daily_recheck, operation)
            if retries is None:
                return ReadSlice({"status": "manual_review", "operation": operation, "reason": "recheck_budget"})
            if retries is False:
                return ReadSlice({"status": "waiting", "operation": operation, "reason": "recheck_cooldown"}, resume_after=90)
            result = await service.reconcile(owner, operation, unresolved["version"], unresolved["digest"],
                                             authorize=may_reconcile)
            if result == "succeeded":
                return ReadSlice({"status": "verified", "operation": operation}, resume_after=90)
            return ReadSlice({"status": "unknown", "operation": operation, "checks": retries},
                             resume_after=90 * retries if retries < 3 else None)
        if await asyncio.to_thread(self.ledger.daily_frozen_on_other_account, owner, bot):
            return ReadSlice({"status": "manual_review", "reason": "previous_bot_receipt_pending"})
        if any(row["state"] == "failed" for row in attempts):
            return ReadSlice({"status": "paused", "reason": "platform_rejected"})
        if any(row["state"] == "not_submitted" for row in attempts):
            return ReadSlice({"status": "paused", "reason": "preflight_paused"})
        if len(attempts) >= policy["quota"]:
            return ReadSlice({"status": "paused", "reason": "daily_quota"})
        gap = await asyncio.to_thread(self.write_gap_seconds)
        last_verified = max((row["submitted_at"] for row in attempts
                             if row["state"] == "succeeded" and row["submitted_at"] is not None), default=None)
        if last_verified is not None:
            # Allow the fixed tool's full interval before allocating another write.
            ready = last_verified + gap + 1
            if ready >= stops:
                return ReadSlice({"status": "paused", "reason": "write_cooldown_outside_window"})
            if (delay := ready - self.ledger.clock()) > 0:
                return ReadSlice({"status": "waiting", "reason": "write_cooldown"}, resume_after=delay)
        _, start, end, _, _ = self._window(policy, self.ledger.clock())
        used = {source for row in attempts for source in row["payload"].get("daily_sources", ())}
        cards = await self.memory.daily_bot_readings(bot, start, end)
        sources = {}
        for entry in cards:
            ref = resolve(entry.source_ref or "")
            title = " ".join(entry.text.split())[:100]
            synopsis = " ".join((entry.synopsis or "").split())[:180]
            if (ref and ref.url == entry.source_ref and ref.url not in used and title and synopsis
                    and not sensitive_information(title + "\n" + synopsis) and "@" not in title + synopsis
                    and "://" not in title + synopsis):
                material = "公开视频的已核实内容" if ref.kind == "video" else "公开正文"
                sources.setdefault(ref.url, ({"标题": title, "概括": synopsis, "材料": material}, entry))
        if not sources:
            return ReadSlice({"status": "waiting", "reason": "no_completed_public_evidence"}, resume_after=120)
        modes = policy["scopes"]
        scope = "summary" if "summary" in modes and ("highlight" not in modes or len(sources) > 1) else "highlight"
        selected = list(sources)[:3 if scope == "summary" else 1]
        proof = tuple(sources[url][1] for url in selected)
        if not await asyncio.to_thread(allowed):
            return ReadSlice({"status": "skipped", "reason": "authorization_changed"})
        draft = await self.draft(policy["schedule"], scope, tuple(sources[url][0] for url in selected))
        prose = bili_plain_text(draft) if isinstance(draft, str) else ""
        if (not prose or sensitive_information(prose) or re.search(r"@|＠|://|www\.|^\s*/", prose, re.I | re.M)
                or len(prose.encode()) > 900):
            return ReadSlice({"status": "waiting", "reason": "public_reflection_unavailable"}, resume_after=120)
        body = prose + "\n\n" + "\n".join(selected)
        payload = {"account": bot, "body": body, "audience": "public", "media": [], "daily_sources": selected}
        operation = prefix + str(len(attempts) + 1)

        def verify(document, current_scope, local_day, zone):
            return (document == payload and current_scope == scope and local_day == day and len(body.encode()) <= 1500
                    and all(start <= item.occurred_at < min(end, self.ledger.clock()) for item in proof)
                    and self.memory.daily_readings_active(bot, proof))

        result = await service.dispatch_daily(owner, operation, payload, revision=policy["revision"],
                                              scope=scope, verify=verify, authorize=allowed)
        if result == "not_claimed":
            return ReadSlice({"status": result, "operation": operation, "reason": "authorization_evidence_or_pending"})
        if result == "not_submitted":
            return ReadSlice({"status": result, "operation": operation, "reason": "preflight_paused"})
        if result == "failed":
            return ReadSlice({"status": result, "operation": operation, "reason": "platform_rejected"})
        delay = (90 if result == "unknown"
                 else max(90, gap + 1) if len(attempts) + 1 < policy["quota"] else None)
        return ReadSlice({"status": result, "operation": operation}, resume_after=delay)
