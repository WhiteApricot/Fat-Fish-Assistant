"""A bounded schedule for previously verified Bilibili reply targets."""

import asyncio
from dataclasses import asdict
from datetime import datetime, time
import json
import os
import re
from zoneinfo import ZoneInfo

from fat_fish.external_platform.bili_comment_post import CommentIntent
from fat_fish.integrations.bilibili_read import read_target, resolve


def _window(config, stamp):
    local = datetime.fromtimestamp(stamp, ZoneInfo(config["timezone"]))
    if not config["starts"] <= local.strftime("%H:%M") < config["stops"] or stamp >= config["expires"]:
        return None
    end = datetime.combine(local.date(), time.fromisoformat(config["stops"]), local.tzinfo)
    return min(end.timestamp(), config["expires"])


def _request_window(args, now):
    if not 5 <= len(args) <= 9 or args[0] != "on":
        raise ValueError("Reply watch requires one to four verified targets")
    _, zone, starts, stops, expiration, *targets = args
    zone = ZoneInfo(zone)
    expires = datetime.fromisoformat(expiration)
    if (any(not re.fullmatch(r"[0-9]{2}:[0-9]{2}", s) for s in (starts, stops))
            or time.fromisoformat(starts) >= time.fromisoformat(stops)
            or expires.tzinfo is None or not now < expires.timestamp() <= now + 31 * 86_400):
        raise ValueError("Invalid reply watch window or lifetime")
    return zone, starts, stops, expires, targets


async def verify_reply_watch_links(tasks, message, principal, args):
    """Resolve only explicit canonical links to anonymous, verified comment coordinates."""
    if not args or args[0] != "on":
        return {}
    _, _, _, _, selectors = _request_window(args, tasks.store.clock())
    # Keep existing opaque task selectors available; they never initiate a read here.
    explicit_links = [value for value in selectors if "://" in value]
    if not explicit_links:
        return {}
    bot = os.getenv("FFA_BILI_BOT_UID")
    service = tasks.autonomous_comments
    revision = service.revision() if service is not None else None

    def allowed():
        return (bot and os.getenv("FFA_BILI_BOT_UID") == bot and tasks.authorized(message, principal)
                and revision is not None and service.revision() == revision
                and callable(getattr(tasks.summarizer, "suggest_reply", None)))

    if not await asyncio.to_thread(allowed):
        raise PermissionError("Reply watch link verification is not available")
    verified = {}
    async with asyncio.timeout(35):
        for url in dict.fromkeys(explicit_links):
            reference = resolve(url)
            if reference is None or reference.url != url or reference.kind not in {"dynamic", "video"}:
                raise ValueError("Expected a canonical public Bilibili video or dynamic URL")
            if not await asyncio.to_thread(allowed):
                raise PermissionError("Reply watch link verification was revoked")
            observed = json.loads(await read_target(url, public_only=True))
            if not await asyncio.to_thread(allowed):
                raise PermissionError("Reply watch link verification was revoked")
            if (not isinstance(observed, dict) or observed.get("source") != asdict(reference)
                    or observed.get("authentication") != "anonymous"
                    or observed.get("status") not in {"partial", "complete"}):
                raise ValueError("Link comment source could not be publicly verified")
            metadata = observed.get("metadata", {})
            coordinates = ({"oid": metadata.get("aid"), "type": 1} if reference.kind == "video"
                           else metadata.get("comment_target") or {})
            verified[url] = CommentIntent(url, coordinates.get("oid"), coordinates.get("type"), "read-only")
    return verified


def configure_reply_watch(tasks, message, principal, args, *, verified_targets=None):
    bot = os.getenv("FFA_BILI_BOT_UID")
    if not bot:
        raise ValueError("Bot UID required")

    def authorized():
        return os.getenv("FFA_BILI_BOT_UID") == bot and tasks.authorized(message, principal, require_web=False)

    if not authorized():
        raise PermissionError("Reply watch requires the owner")
    if not args:
        return tasks.store.reply_watch(bot)
    if args == ("off",):
        tasks.store.save_reply_watch(bot, None, authorize=authorized)
        return tasks.store.reply_watch(bot)
    now = tasks.store.clock()
    zone, starts, stops, expires, parents = _request_window(args, now)
    service = tasks.autonomous_comments
    interaction = service.revision() if service is not None else None
    if interaction is None or not callable(getattr(tasks.summarizer, "suggest_reply", None)):
        raise ValueError("Reply watch requires the interaction grant and DSH")
    targets = {}
    prior = None
    if parents:
        for parent in parents:
            if "://" in parent:
                intent = (verified_targets or {}).get(parent)
                if (not isinstance(intent, CommentIntent) or intent.target != parent
                        or intent.root is not None or intent.body != "read-only"):
                    raise ValueError("Reply watch link has not been publicly verified")
            else:
                intent = tasks.verified_reply_target(message, principal, parent)
            targets[intent.target] = {"target": intent.target, "oid": intent.oid, "comment_type": intent.comment_type}
    else:
        existing = tasks.store.reply_watch(bot)
        prior = existing["revision"] if existing else None
        scope = existing["config"] if existing else None
        if (not scope or scope["room"] != message.conversation.storage_key or scope["sender"] != message.sender.subject
                or scope["principal"] != principal or not 1 <= len(scope["targets"]) <= 4):
            raise ValueError("No verified watch targets in this owner conversation")
        targets = {target["target"]: target for target in scope["targets"]}

    def may_save():
        if not authorized():
            return False
        if prior is None:
            return True
        current = tasks.store.reply_watch(bot)
        return current is not None and current["revision"] == prior
    config = {"room": message.conversation.storage_key, "sender": message.sender.subject, "principal": principal,
              "timezone": zone.key, "starts": starts, "stops": stops, "expires": expires.timestamp(),
              "since": int(now), "targets": list(targets.values()), "interaction": interaction}
    tasks.store.save_reply_watch(bot, config, authorize=may_save)
    return tasks.store.reply_watch(bot)


def enqueue_reply_watch(tasks):
    bot = os.getenv("FFA_BILI_BOT_UID")
    if not bot or not callable(getattr(tasks.summarizer, "suggest_reply", None)):
        return False
    plan = tasks.store.reply_watch(bot)
    config = plan["config"] if plan else None
    now = tasks.store.clock()
    expires = _window(config, now) if config else None
    if expires is None or tasks.autonomous_comments is None or tasks.autonomous_comments.revision() != config["interaction"]:
        return False
    offset = plan["offset"]
    target = config["targets"][offset % len(config["targets"])]
    seed = {"room": config["room"], "sender": config["sender"], "principal": config["principal"],
            "message": f"reply-watch-{bot}-{plan['revision']}-{offset}", "target": target["target"],
            "platform_account": tasks._platform_account(), "reply_auto_revision": config["interaction"],
            "reply_candidates": {"oid": target["oid"], "comment_type": target["comment_type"]},
            "reply_watch": {"bot": bot, "revision": plan["revision"], "since": config["since"]}}
    message = tasks._source_message(seed)
    if not tasks.authorized(message, config["principal"]):
        return False
    return tasks.store.admit_reply_watch(bot, plan["revision"], offset,
                                        tasks.namespace(message, config["principal"]), seed, min(expires, now + 600))


def reply_watch_current(tasks, watch):
    plan = tasks.store.reply_watch(watch["bot"])
    return (plan is not None and plan["revision"] == watch["revision"] and plan["config"] is not None
            and _window(plan["config"], tasks.store.clock()) is not None)
