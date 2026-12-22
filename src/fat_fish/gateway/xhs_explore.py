"""Trusted owner commands and scheduled public reading. No publishing authority here."""

import asyncio
from dataclasses import replace
import random
import sqlite3
import time

from fat_fish.communication.model import ChatKind, Outgoing
from fat_fish.core.identity import Role
from fat_fish.external_platform.policy import Channel
from fat_fish.external_platform.share import ShareDispatch
from fat_fish.external_platform.xhs_auth import Unavailable
from fat_fish.memory.experience import sensitive_information
from fat_fish.gateway.xhs_read import deep
from fat_fish.gateway.management_event import settings_reply
from fat_fish.tasks.xhs_explore import DAY, ExploreStore, Schedule, matches, version


def _authorized(runtime, msg, principal):
    current = runtime.authorize(msg)
    return bool(msg.conversation.kind is ChatKind.PRIVATE and current
                and current.role == Role.OWNER and current.principal_id == principal)


def _configure(p, args, now):
    match args:
        case ["interest", who, verb, *rest] if who in ("mine", "bot"):
            if not rest and verb in ("on", "off"):
                return replace(p, **{"use_" + who: verb == "on"})
            if rest and verb in ("add", "remove"):
                value = " ".join(rest)
                terms = tuple(t for t in getattr(p, who) if t != value)
                return replace(p, **{who: terms + ((value,) if verb == "add" else ())})
        case ["explore", mode] if mode in ("on", "off"):
            return replace(p, enabled=mode == "on")
        case ["explore", "schedule", hour]:
            return replace(p, hour=int(hour))
        case ["explore", "budget", count]:
            return replace(p, budget=int(count))
        case ["explore", "exclude", *terms] if terms:
            return replace(p, exclude=() if terms == ["clear"] else terms)
        case ["daily-recommendation", "off"]:
            return replace(p, channel="")
        case ["daily-recommendation", "on", channel, hour] if channel in ("here", "qq", "lark"):
            return replace(p, channel=channel, send_hour=int(hour))
        case ["policy", "schedule", hour, interval]:
            return replace(p, digest_hour=int(hour), interval=int(interval))
        case ["policy", "on", mode, *days] if len(days) <= 1:
            if days and not 1 <= int(days[0]) <= 365:
                raise ValueError
            return replace(p, digest=mode, expiry=now + int(days[0]) * DAY if days else 0)
        case ["policy", "off"]:
            return replace(p, digest="", expiry=0)
    raise ValueError("invalid schedule")


def _status(p, now):
    expiry = "已到期" if p.expiry and p.expiry <= now else (
        f"剩余约 {(p.expiry-now+DAY-1)//DAY} 天" if p.expiry else "长期")
    return (f"北京时间 · 设置版本 {p.revision}\n"
            f"探索 {'开启' if p.enabled else '关闭'}，每天 {p.hour} 时，24 小时预算 {p.budget} 篇。\n"
            f"定时推荐 {p.channel or '关闭'}，{p.send_hour} 时，手动与定时合计 24 小时最多三篇。\n"
            f"本地总结 {p.digest or '关闭'}，{p.digest_hour} 时，每 {p.interval} 天，{expiry}。不自动发布。")


def _shared_interests(gateway, principal, fallback_p=None):
    cs = getattr(gateway, "chat_settings", None)
    if cs is not None and hasattr(cs, "external_interest_topics"):
        try:
            bot_topics = tuple(cs.external_interest_topics("bot", "assistant", purpose="exploration") or ())
        except Exception:
            bot_topics = ()
        try:
            mine_topics = tuple(cs.external_interest_topics("user", principal, purpose="recommendation") or ())
        except Exception:
            mine_topics = ()
        return bot_topics, mine_topics
    if fallback_p is not None:
        return (fallback_p.bot if fallback_p.use_bot else ()), (fallback_p.mine if fallback_p.use_mine else ())
    return (), ()


def _interest_matches(text, topics, exclude):
    if matches(text, exclude):
        return False
    return not topics or matches(text, topics)


MIN_EXPLORATION_LIKES = 30
EXPLORE_PER_RUN = 3


def _clean_summary(text, limit=160):
    lines = []
    for raw in str(text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith(("https://www.xiaohongshu.com/explore/", "http://www.xiaohongshu.com/explore/")):
            continue
        if line.startswith(("共 ", "仅有文字证据", "未读取视频内容", "本次未能保存阅读记录", "按序观察")):
            continue
        if "缺少视觉证据" in line:
            continue
        lines.append(line)
    # First line is the title repeated by deep().
    body = " ".join(lines[1:] if len(lines) > 1 else lines).strip()
    if len(body) <= limit:
        return body
    cut = body[:limit]
    for sep in ("。", "！", "？", "；", "\n"):
        idx = cut.rfind(sep)
        if idx >= limit // 2:
            return cut[:idx + 1]
    return cut.rstrip() + "…"


async def _compose_push_message(gateway, row, url, authorize):
    from fat_fish.persona.persona_reply import public_default_voice, request_public_text

    title = str(row["title"] if "title" in row.keys() else "无标题").strip()
    synopsis = str(row["synopsis"] if "synopsis" in row.keys() else "").strip()
    fallback = f"我刚刚逛小红书看到一篇挺有意思的笔记，分享给你看看：\n\n《{title}》\n{url}"
    ctx = getattr(gateway, "context", None)
    if ctx is None or not title:
        return fallback
    try:
        material = {"笔记标题": title[:100], "公开内容摘要": synopsis[:400]}
        voice = await public_default_voice(ctx)
        if voice:
            material["语气参考"] = voice
        async with asyncio.timeout(20):
            intro = await request_public_text(
                ctx, "xhs:reading", material,
                instructions=(
                    "请用肥鱼助手平时聊天的自然口吻，写 1 到 2 句简短推荐语，向主人分享这篇你刚读到的小红书笔记。"
                    "不要使用【系统】前缀、不要罗列图片数量或分析过程、不要输出链接或 @ 符号、不要编造材料中没有的内容。"
                ),
            )
    except Exception:
        intro = None
    if not await authorize():
        return fallback
    clean = str(intro or "").strip()
    if not clean or "://" in clean or clean.startswith("【系统】") or sensitive_information(clean):
        return fallback
    return f"{clean[:220]}\n\n《{title}》\n{url}"


async def _explore(gateway, client, db, p, message, authorize, now, runtime, *, prefer_mine=False):
    if not p.budget or not await authorize():
        return "当前无可用探索额度或授权。"
    bot_topics, mine_topics = _shared_interests(gateway, p.principal, p)
    if prefer_mine:
        if not mine_topics:
            return "探索并推荐需要先启用你的推荐兴趣。可用 /xhs interest mine on 和 /xhs interest mine add <主题> 设置。"
        terms = mine_topics
    else:
        terms = bot_topics
    rows = await client.search(random.choice(terms)) if terms else await client.feed()
    like_lookup = getattr(client, "like_count", lambda _nid: None)
    per_run = min(p.budget, EXPLORE_PER_RUN)
    read = []
    for target, title in rows[:30]:
        if (not title or title == "无标题" or matches(title, p.exclude)
                or sensitive_information(title)):
            continue
        likes = like_lookup(target.note)
        if likes is not None and likes < MIN_EXPLORATION_LIKES:
            continue
        if not await authorize():
            break
        if not db.reserve(p, target.note, now):
            continue
        pub_read = getattr(client, "public_read", None) or client.read
        card = await pub_read(target.note)
        if not card.get("image_list") and len(str(card.get("desc") or "").strip()) < 15:
            continue
        digest = version(card, target.note)
        if not digest or matches(card["title"] + card["desc"], p.exclude) or not await authorize():
            continue
        def owner():
            return _authorized(runtime, message, p.principal) and db.settings().get(p.principal, p) == p

        result = await deep(gateway, client, message, p.principal, card, owner)
        if not await authorize():
            break
        db.finish(p, card, digest)
        summary = _clean_summary(result)
        note_title = (card.get("title") or title or "无标题").strip()
        block = f"{len(read) + 1}. 《{note_title}》\n{summary}\n{target.web_url}" if summary else f"{len(read) + 1}. 《{note_title}》\n{target.web_url}"
        read.append(block)
        if len(read) >= per_run:
            break
    if not read:
        return "没有符合条件的新公开笔记，或已达到阅读预算。"
    return f"本次探索共读完 {len(read)} 篇小红书笔记：\n\n" + "\n\n".join(read)


async def _valid(client, row, authorize):
    if not await authorize():
        return False
    note = row["note"]
    if (not getattr(client, "_targets", None) or note not in client._targets) and hasattr(client, "resolve_missing_token"):
        row_title = row["title"] if "title" in row.keys() else ""
        resolved = await client.resolve_missing_token(note, row_title or "")
        if resolved is not None:
            note = resolved.note
    pub_read = getattr(client, "public_read", None) or client.read
    fresh = await pub_read(note)
    return version(fresh, row["note"]) == row["digest"] and await authorize()


async def _recommend(client, db, p, authorize, now, *, mine_topics=None):
    topics = p.mine if mine_topics is None else mine_topics
    for row in db.recent(p, now - 30 * DAY):
        if not _interest_matches(row["title"] + row["synopsis"], topics, p.exclude):
            continue
        if await _valid(client, row, authorize):
            token = db.offer(p, row["note"], now)
            if token:
                return token, row
    return None, None


def _link(row, client=None):
    from fat_fish.external_platform.xhs_notes import Target
    targets = getattr(client, "_targets", None) or {}
    target = targets.get(row["note"])
    row_token = row["xsec_token"] if "xsec_token" in row.keys() else ""
    url = target.web_url if target is not None else Target(row["note"], row_token or "").web_url
    return f"《{row['title']}》\n{url}"


async def _share(runtime, client, db, p, message, channel, token, authorize, now, *, mine_topics=None, gateway=None):
    if channel not in ("qq", "lark", "here"):
        return "该渠道尚未核实真实送达能力。"
    row = db.lookup(p, token, now)
    topics = p.mine if mine_topics is None else mine_topics
    if not row or not _interest_matches(row["title"] + row["synopsis"], topics, p.exclude) or not await _valid(client, row, authorize):
        return "推荐不可用、已使用或来源发生变化。"
    requested = Channel(message.conversation.provider.platform if channel == "here" else channel)
    routes = ShareDispatch(runtime, None)

    def route():
        return routes.observed_messaging_route(p.principal, requested, message.conversation)

    account, room = route()
    if channel == "here" and room != message.conversation:
        return "当前会话不可投递。"

    def allowed():
        return (_authorized(runtime, message, p.principal) and db.settings().get(p.principal, p) == p
                and runtime.identities.principal_id(account) == p.principal
                and route() == (account, room) and not (client.root.parent / "disabled").exists())

    if not allowed() or not db.dispatch(p, row["token"], channel):
        return "未授权或已有发送记录。"
    targets = getattr(client, "_targets", None) or {}
    from fat_fish.external_platform.xhs_notes import Target
    target = targets.get(row["note"])
    row_token = row["xsec_token"] if "xsec_token" in row.keys() else ""
    url = target.web_url if target is not None else Target(row["note"], row_token or "").web_url
    body = await _compose_push_message(gateway, row, url, authorize)
    try:
        sent = await runtime.send(account, room, Outgoing(body), "xhs-share:" + row["token"],
                                  proactive=True, recheck=allowed)
    except (OSError, RuntimeError, ValueError, LookupError):
        sent = False
    if sent:
        db.dispatch(p, row["token"], channel, submitted=True)
        return "已提交分享。"
    return "送达未确认，不重复投递。"


async def _digest(client, db, p, authorize, now):
    sources = []
    for row in db.recent(p, now - DAY * p.interval):
        if not matches(row["title"] + row["synopsis"], p.exclude) and await _valid(client, row, authorize):
            sources.append(row["note"])
            if len(sources) >= (1 if p.digest == "highlight" else 4):
                break
    return " ".join(sources)


async def _preview_digest(client, db, p, authorize, now, *, current=False):
    if current:
        ids = (await _digest(client, db, p, authorize, now)).split()
    else:
        latest = db.latest(p, "digest")
        if not latest or not latest["result"]:
            return "暂无可预览的总结。"
        ids = latest["result"].split()
    items = []
    for row in db.recent(p, now - 31 * DAY):
        if (row["note"] in ids and not matches(row["title"] + row["synopsis"], p.exclude)
                and await _valid(client, row, authorize)):
            items.append(_link(row) + "\n" + row["synopsis"][:140])
    if not items:
        return "暂无仍可核实的公开材料。"
    return ("本地阅读" + ("精选" if len(items) == 1 else "摘要") + " · 原文节选，未发布\n" +
            "\n\n".join(items))


async def handle_explore(gateway, message, principal, args, client, account, root, *, runtime, event):
    if not _authorized(runtime, message, principal):
        return "仅限主人私聊。"
    try:
        now = int(time.time())
        db = ExploreStore(root, account)
        p = db.settings().get(principal, Schedule(principal, message.conversation.storage_key))
        words = args.split()

        async def authorize():
            return _authorized(runtime, message, principal) and db.settings().get(principal, p) == p

        if words[:1] == ["interest"]:
            usage = "用法：/xhs interest <mine|bot> [on|off|add 主题|remove 主题]"
            cs = getattr(gateway, "chat_settings", None)
            if cs is not None and hasattr(cs, "configure_external_interest"):
                if len(words) < 2 or words[1] not in ("mine", "bot"):
                    return usage
                kind = "user" if words[1] == "mine" else "bot"
                subject = principal if kind == "user" else "assistant"
                act = words[2] if len(words) > 2 else "list"
                if (act in ("add", "remove") and len(words) < 4) or (act not in ("add", "remove") and len(words) > 3):
                    return usage
                try:
                    state = cs.configure_external_interest(
                        kind, subject, act, " ".join(words[3:]), source=message.event_id,
                        authorize=lambda: _authorized(runtime, message, principal),
                    )
                except ValueError:
                    return usage
                enabled = "开启" if state["enabled"] else "关闭"
                label = "本人推荐兴趣" if kind == "user" else "肥鱼助手自主兴趣"
                topics = "、".join(state["topics"])[:850] or "暂无"
                return f"{label}（{enabled}）：{topics}。"
            if len(words) <= 2:
                return (f"本人推荐兴趣（{'开启' if p.use_mine else '关闭'}）：{'、'.join(p.mine) or '暂无'}。\n"
                        f"肥鱼助手自主兴趣（{'开启' if p.use_bot else '关闭'}）：{'、'.join(p.bot) or '暂无'}。")
        _, mine_topics = _shared_interests(gateway, principal, p)
        if words in (["explore"], ["explore", "run"]):
            return await _explore(gateway, client, db, p, message, authorize, now, runtime)
        if words == ["explore", "push"]:
            explored = await _explore(gateway, client, db, p, message, authorize, now, runtime, prefer_mine=True)
            if explored.startswith("探索并推荐需要先启用你的推荐兴趣"):
                return explored
            token, row = await _recommend(client, db, p, authorize, now, mine_topics=mine_topics)
            if not token:
                return explored + "\n\n当前没有新的匹配笔记或已达今日推荐额度。"
            channel = p.channel or "here"
            sent_msg = await _share(runtime, client, db, p, message, channel, token, authorize, now,
                                    mine_topics=mine_topics, gateway=gateway)
            return f"{explored}\n\n推荐推送：{sent_msg}"
        if words == ["recommend"]:
            token, row = await _recommend(client, db, p, authorize, now, mine_topics=mine_topics)
            return f"{_link(row, client)}\n推荐号 {token}" if token else "没有新的匹配笔记或已达推荐额度。"
        if words == ["recommend", "off"]:
            updated = replace(p, channel="", revision=p.revision + 1)
            db.save(updated, now)
            return settings_reply(event, "主动推荐已关闭。", applied=True)
        if words == ["recommend", "status"]:
            return f"主动推荐：{'已开启 · ' + p.channel + f' 每日 {p.send_hour} 时' if p.channel else '已关闭'}。"
        if words == ["schedule"]:
            return (f"肥鱼助手自主探索：{'开启' if p.enabled else '关闭'}，"
                    f"每日 {p.hour} 时，24 小时预算 {p.budget} 篇。")
        if words[:2] == ["schedule", "on"]:
            updated = replace(p, enabled=True, revision=p.revision + 1)
            db.save(updated, now)
            return settings_reply(event, f"肥鱼助手自主探索已开启，每日 {updated.hour} 时，24 小时预算 {updated.budget} 篇。", applied=True)
        if words[:2] == ["schedule", "off"]:
            updated = replace(p, enabled=False, revision=p.revision + 1)
            db.save(updated, now)
            return settings_reply(event, "肥鱼助手自主探索已关闭。", applied=True)
        if words[0] == "share" and 2 <= len(words) <= 3:
            return await _share(runtime, client, db, p, message, words[1], words[2] if len(words) == 3 else "",
                                authorize, now, mine_topics=mine_topics, gateway=gateway)
        if words == ["policy", "reconcile"]:
            return await _preview_digest(client, db, p, authorize, now)
        if words == ["policy", "preview"]:
            return await _preview_digest(client, db, p, authorize, now, current=True)
        if len(words) == 1 or words[1:] == ["status"]:
            status = _status(p, now) + "\n排除词：" + ("、".join(p.exclude) or "无")
            for kind, label in (("read", "探索"), ("send", "推荐")):
                latest = db.latest(p, kind)
                if latest:
                    status += f"\n上次定时{label}：{latest['result']}"
            return status
        updated = replace(_configure(p, words, now), revision=p.revision + 1)
        if updated.channel == "here" and words[:2] == ["daily-recommendation", "on"]:
            updated = replace(updated, room=message.conversation.storage_key)
        if not await authorize():
            return "授权已发生变化。"
        db.save(updated, now)
        return settings_reply(event, _status(updated, now), applied=True)
    except (OSError, ValueError, LookupError, sqlite3.Error, Unavailable):
        return "请核对参数、公开来源、目标渠道及当前授权。"


async def tick(gateway, client, authorize):
    now = int(time.time())
    db = ExploreStore(client.root, client.account)
    runtime = gateway.communication()
    for p in db.settings().values():
        message = p.event(now)

        async def allowed():
            return (await authorize() and _authorized(runtime, message, p.principal)
                    and db.settings().get(p.principal) == p)

        for kind, day in p.due(now):
            if not await allowed() or not db.job(p, kind, day):
                continue
            try:
                if kind == "read":
                    await _explore(gateway, client, db, p, message, allowed, now, runtime)
                    result = "已检查"
                elif kind == "send":
                    token, _ = await _recommend(client, db, p, allowed, now)
                    result = (await _share(runtime, client, db, p, message, p.channel, token, allowed, now, gateway=gateway)
                              if token else "无候选")
                else:
                    result = await _digest(client, db, p, allowed, now)
            except (Unavailable, OSError, ValueError, LookupError, sqlite3.Error):
                result = "未确认"
            db.job(p, kind, day, result)
