"""A bounded schedule for previously verified Bilibili reply targets."""

from datetime import datetime, time
import os
import re
from zoneinfo import ZoneInfo


def _window(config, stamp):
    local = datetime.fromtimestamp(stamp, ZoneInfo(config["timezone"]))
    if not config["starts"] <= local.strftime("%H:%M") < config["stops"] or stamp >= config["expires"]:
        return None
    end = datetime.combine(local.date(), time.fromisoformat(config["stops"]), local.tzinfo)
    return min(end.timestamp(), config["expires"])


def configure_reply_watch(tasks, message, principal, args):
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
    if not 6 <= len(args) <= 9 or args[0] != "on":
        raise ValueError("Reply watch requires one to four verified targets")
    _, zone, starts, stops, expiration, *parents = args
    zone = ZoneInfo(zone)
    expires = datetime.fromisoformat(expiration)
    now = tasks.store.clock()
    if (any(not re.fullmatch(r"[0-9]{2}:[0-9]{2}", s) for s in (starts, stops))
            or time.fromisoformat(starts) >= time.fromisoformat(stops)
            or expires.tzinfo is None or not now < expires.timestamp() <= now + 31 * 86_400):
        raise ValueError("Invalid reply watch window or lifetime")
    service = tasks.autonomous_comments
    interaction = service.revision() if service is not None else None
    if interaction is None or not callable(getattr(tasks.summarizer, "suggest_reply", None)):
        raise ValueError("Reply watch requires the interaction grant and DSH")
    targets = {}
    for parent in parents:
        intent = tasks.verified_reply_target(message, principal, parent)
        targets[intent.target] = {"target": intent.target, "oid": intent.oid, "comment_type": intent.comment_type}
    config = {"room": message.conversation.storage_key, "sender": message.sender.subject, "principal": principal,
              "timezone": zone.key, "starts": starts, "stops": stops, "expires": expires.timestamp(),
              "since": int(now), "targets": list(targets.values()), "interaction": interaction}
    tasks.store.save_reply_watch(bot, config, authorize=authorized)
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
