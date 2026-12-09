"""Inspect recent Bot notifications by corroborating exact public thread coordinates."""

import asyncio
from dataclasses import asdict, replace
import json
import os
from pathlib import Path
import re
import subprocess
import time

from fat_fish.communication.model import Account
from fat_fish.core.identity import Role
from fat_fish.external_platform.bili_access import BiliAccessStore
from fat_fish.external_platform.bili_comment_post import CommentIntent, WhaleCommentPublisher, public_comment_point
from fat_fish.integrations.bili_chat_video import focused_video_read, video_evidence_followup, video_focus
from fat_fish.integrations.bilibili_read import (
    _finish_blocking_read, _run_read_process, read_public_comments, read_target, read_target_thread,
    resolve, whale_tool_environment,
)
from fat_fish.memory.experience import sensitive_information


_QUESTION = re.compile(r"(?:讲|说)(?:的是|了|的)?(?:什么|啥)|主要是什么|有什么|有哪些|怎么样")
_READ_VERB = re.compile(r"总结|概括|梳理|介绍|解释|读(?:一)?下|看(?:一)?下|查(?:一)?下")
_READ_SUBJECT = re.compile(r"视频|动态|这一条|这条|这个|这篇|正文|原文|字幕|内容|评[论論]|热评|熱評|弹幕|彈幕|楼中楼|樓中樓")
_POLITE_REQUEST = re.compile(r"帮我|请|能不能|能否|可以")
_READ_SELECTION = re.compile(
    r"^(?:(?:请|麻烦|帮我|能不能|能否|可以|想请你|你)\s*)*"
    r"(?:挑(?:选)?|选(?:出)?|找(?:出)?|列出|摘录|引用|说说|讲讲|告诉我|分析|对照|解释|看看|读读|查查)"
)
_FOCUSED_QUESTION = re.compile(r"什么|哪些|哪(?:一|几)?[条句段]|哪(?:一|几)?个|为何|为什么|怎么|何处|哪里|谁|呢[。！？!?]?$|[？?]")
_LEADING_MENTION = re.compile(r"^[＠@][^\s，,：:]+[\s，,：:]+")
_INTERACTION_REQUEST = re.compile(
    r"点赞|收藏|转发|私信|关注|举报|拉黑|删除|发布|发表|置顶|改权限|发(?:送|一?条)\s*(?:评论|弹幕|动态)"
    r"|(?:不要|别|无需|不用|不必)\s*(?:回[复覆]|互动)"
)
_DECLINED_READING = re.compile(r"(?:不要|别|不用|无需|不必)\s*(?:帮我\s*)?(?:读|看|查|总结|概括|解释|分析)")
_MENTION_CLAUSES = re.compile(r"[，,。；;\n]|(?<=[！？!?])")
_MAX_CONTEXT_BYTES = 4800


def mention_actor_allowed(runtime, policy_db, bot, proof):
    """Recheck that this exact verified public mention can open a read request."""
    if not isinstance(proof, dict):
        return False
    candidate, notice = proof.get("candidate"), proof.get("notice")
    if not isinstance(candidate, dict) or candidate.get("trigger") != "verified_mention" or not isinstance(notice, dict):
        return False
    actor = notice.get("author")
    if not CommentIntent._id(bot) or not CommentIntent._id(actor) or actor == bot:
        return False
    owner = False
    for address, slot in runtime.connections.copy().items():
        if address.platform != "bilibili" or not slot.enabled or slot.provider.bot != bot:
            continue
        _, role = runtime.identities.resolve_principal(Account(address, actor))
        if role == Role.BLOCKED:
            return False
        owner = owner or role == Role.OWNER
    return BiliAccessStore(policy_db, bot).resolve(actor, authenticated=True, owner=owner)["may_read"]


def _mention_question(text, *, native_prefix_removed=False):
    text = text.strip()
    if not native_prefix_removed and text.startswith(("@", "＠")):
        text, matched = _LEADING_MENTION.subn("", text)
        if not matched:
            return ""
    return "，".join(clause for clause in _MENTION_CLAUSES.split(text) if not _DECLINED_READING.search(clause))


def mention_requests_context(candidate):
    if (not isinstance(candidate, dict) or candidate.get("trigger") != "verified_mention"
            or candidate.get("truncated") or candidate.get("native_prefix_unmatched")):
        return False
    text = candidate.get("text")
    if (not isinstance(text, str) or _INTERACTION_REQUEST.search(text)
            or sensitive_information(text) or "://" in text):
        return False
    command = _mention_question(text, native_prefix_removed=candidate.get("native_prefix_removed") is True)
    if not _READ_SUBJECT.search(command):
        return False
    fields, _ = video_focus(command)
    if fields & _COVERAGE.keys():
        clauses = _MENTION_CLAUSES.split(command)
        if any(_READ_SELECTION.match(clause.strip()) for clause in clauses):
            return True
        if _FOCUSED_QUESTION.search(command) and video_evidence_followup(command, fields):
            return True
        if any(_FOCUSED_QUESTION.search(clause) and video_focus(clause)[0] & _COVERAGE.keys()
               for clause in clauses):
            return True
    return bool(_QUESTION.search(command) or (
        _READ_VERB.search(command) and (_READ_VERB.match(command) or _POLITE_REQUEST.search(command))))


def mention_read_rejection(runtime, policy_db, bot, proof):
    """Separate public-read intent rejection from reader admission rejection."""
    if proof.get("candidate", {}).get("trigger") != "verified_mention":
        return None
    if not mention_requests_context(proof["candidate"]):
        return "mention_not_read_request"
    if not mention_actor_allowed(runtime, policy_db, bot, proof):
        return "reply_not_authorized"
    return None


_COVERAGE = {
    "thread": "public_thread_sample",
    "comments": "public_comment_sample",
    "danmaku": "public_danmaku_sample",
    "subtitles": "public_subtitle_sample",
}
_SEPARATE_COMMENTS = re.compile(r"评论(?:和|及|、)楼中楼|楼中楼(?:和|及|、)评论")


def _sample_text(scope, limit, *, timed=False):
    if not isinstance(scope, dict) or scope.get("status") != "sampled":
        return None
    rows = scope.get("items", scope.get("sample"))
    if not isinstance(rows, list):
        return None
    texts = []
    for row in rows:
        text = row.get("text") if isinstance(row, dict) else None
        if not isinstance(text, str) or not text.strip() or sensitive_information(text) or "://" in text:
            continue
        text = text.strip()[:200]
        if timed:
            start, end = row.get("start_seconds"), row.get("end_seconds")
            if type(start) not in {int, float} or type(end) not in {int, float} or not 0 <= start < end <= 1_000_000:
                continue
            text = f"{start:.2f}–{end:.2f} 秒：{text}"
        texts.append(text)
        if not timed and len(texts) == limit:
            break
    if timed and len(texts) > limit:
        # Include the end of the public subtitle track within the small evidence budget.
        tail = limit // 2
        texts = texts[:limit - tail] + (texts[-tail:] if tail else [])
    return "\n".join(texts) or None


async def _mention_samples(reference, fields, part, candidate, coords, allow_fetch):
    if not callable(allow_fetch) or not allow_fetch():
        return {}
    oid, comment_type = coords.get("oid"), coords.get("comment_type")
    target = {"oid": oid, "type": comment_type}
    if (not CommentIntent._id(oid) or type(comment_type) is not int
            or (reference.kind == "video" and comment_type != 1)
            or (reference.kind == "dynamic" and comment_type not in {11, 17})):
        return {}
    samples = {}
    shared_fields = fields & {"comments", "danmaku", "subtitles"}
    if reference.kind == "video" and shared_fields and allow_fetch():
        document = json.loads(await focused_video_read(
            reference.url, shared_fields, part, account_reads=False, allowed=allow_fetch,
            cover_attachment=lambda *_: False,
        ))
        if (isinstance(document, dict) and document.get("source") == asdict(reference)
                and document.get("authentication") == "anonymous" and document.get("metadata", {}).get("aid") == oid):
            for field in shared_fields:
                sample = document.get(field, {})
                if not isinstance(sample, dict):
                    continue
                if field == "comments":
                    valid = sample.get("comment_target") == target and sample.get("authentication") == "anonymous"
                else:
                    valid = sample.get("part") == part and (
                        field != "subtitles" or sample.get("authentication") == "anonymous")
                if valid:
                    samples[field] = sample
    if reference.kind == "dynamic" and "comments" in fields and allow_fetch():
        cli = Path(os.getenv("FFA_BILI_WHALE_CLI") or "")
        if cli.is_absolute() and cli.name == "bili.mjs" and cli.is_file():
            sample = await read_public_comments(reference, cli, target)
            if sample.get("comment_target") == target and sample.get("authentication") == "anonymous":
                samples["comments"] = sample
    if "thread" in fields and allow_fetch():
        root = candidate.get("thread_root")
        if CommentIntent._id(root):
            sample = await read_target_thread(reference.url, oid, root, page=1, comment_type=comment_type)
            if (sample.get("source") == asdict(reference) and sample.get("root") == root
                    and sample.get("comment_target") == target and sample.get("authentication") == "anonymous"):
                samples["thread"] = sample
    if not allow_fetch():
        return {}
    return {field: text for field, sample in sorted(samples.items())
            if (text := _sample_text(sample, 6 // len(fields), timed=field == "subtitles"))}


async def read_mention_context(target, proof, authorize, *, coords=None, allow_fetch=None):
    """Read only the explicit watch source, and only for a verified contextual question."""
    candidate = proof.get("candidate") if isinstance(proof, dict) else None
    reference = resolve(target) if isinstance(target, str) else None
    if (not mention_requests_context(candidate) or reference is None or reference.url != target
            or reference.kind not in {"dynamic", "video"} or not await authorize()):
        return None
    fields, part = video_focus(_mention_question(
        candidate["text"], native_prefix_removed=candidate.get("native_prefix_removed") is True,
    ))
    if fields:
        if "thread" in fields and not _SEPARATE_COMMENTS.search(candidate["text"]):
            fields -= {"comments"}
        if len(fields) > 2:
            return {"reason": "mention_evidence_budget", "unavailable": sorted(fields)}
        if not isinstance(coords, dict):
            return None
        try:
            async with asyncio.timeout(38):
                evidence = await _mention_samples(reference, fields, part, candidate, coords, allow_fetch)
        except TimeoutError:
            return {"reason": "mention_evidence_timeout", "unavailable": sorted(fields)}
        if not await authorize():
            return None
        if not evidence:
            return {"reason": "mention_evidence_unavailable", "unavailable": sorted(fields)}
        if len(fields) == 1:
            field, = fields
            return {"kind": reference.kind, "text": evidence[field], "coverage": _COVERAGE[field]}
        return {"kind": reference.kind, "text": json.dumps(evidence, ensure_ascii=False), "coverage": "public_mixed_sample",
                "observed": sorted(evidence), "unavailable": sorted(fields - evidence.keys())}
    raw = await read_target(target, public_only=True, **({"read_subtitles": True} if reference.kind == "video" else {}))
    if not await authorize():
        return None
    evidence = json.loads(raw)
    if not isinstance(evidence, dict):
        return None
    source = evidence.get("source")
    content = evidence.get("text")
    if (source != asdict(reference) or evidence.get("authentication") != "anonymous"
            or evidence.get("status") != "complete" or evidence.get("truncated") is True
            or not isinstance(content, str) or not content.strip() or len(content.encode()) > _MAX_CONTEXT_BYTES
            or sensitive_information(content)):
        return None
    if reference.kind == "dynamic" and evidence.get("body_available") is not True:
        return None
    if reference.kind == "video" and evidence.get("reading_mode") != "public_subtitles":
        return None
    return {"kind": reference.kind, "text": content}


def _notification_coordinates(publisher, intent=None):
    oid, business = (intent.oid, intent.comment_type) if intent else ("account", 0)
    limit = 2 if intent else 8
    bridge = Path(__file__).with_name("bili_reply_notifications.mjs")
    result = _run_read_process(
        ["node", str(bridge), str(publisher.tools), publisher.account, oid, str(business)],
        cwd=publisher.tools, env=whale_tool_environment(publisher.profile),
    )
    if result.returncode or not 0 < len(result.stdout) <= (4096 if intent else 8192):
        raise OSError("Bilibili notifications unavailable")
    value = json.loads(result.stdout)
    if (not isinstance(value, dict) or value.get("bot") != publisher.account or value.get("oid") != oid
            or type(value.get("type")) is not int or value["type"] != business
            or not isinstance(value.get("rows"), list) or len(value["rows"]) > limit):
        raise ValueError("Bilibili notification scope mismatch")
    return value["rows"]


def _strip_native_bot_prefix(text, account, labels):
    if not text.startswith(("@", "＠")) or not isinstance(labels, dict):
        return text
    matching = [(len(name), uid) for uid, name in labels.items()
                if isinstance(name, str) and 0 < len(name) <= 64 and text[1:].startswith(name)]
    if not matching:
        return text
    length, uid = max(matching)
    if uid != account or sum(size == length for size, _ in matching) != 1:
        return text
    return text[length + 1:].lstrip(" \t\r\n，,：:、\u00a0\u200b\u200c\u200d\u3000\ufeff")


async def _verified_candidate(publisher, intent, coordinates, now, *, include_parent=False):
    if not isinstance(coordinates, dict):
        return None
    reply, root, author, stamp = (coordinates.get(name) for name in ("reply", "root", "author", "time"))
    if (not CommentIntent._id(reply) or not CommentIntent._id(author) or author == publisher.account
            or (root != "0" and (not CommentIntent._id(root) or root == reply))
            or type(stamp) is not int or not now - 86_400 <= stamp <= now):
        return None
    lookup = intent if root == "0" else replace(intent, root=root, parent=reply)
    incoming = await publisher.read_public(lookup, reply)
    if (not public_comment_point(incoming, intent, reply, root) or incoming["author"] != author
            or type(incoming.get("created")) is not int or not now - 86_400 <= incoming["created"] <= stamp):
        return None
    mentions, text = incoming.get("mentions"), incoming.get("body")
    if not isinstance(text, str) or not text.strip() or sensitive_information(text):
        return None
    parent_text = None
    removed_prefix = unmatched_prefix = False
    raw_text = text.strip()
    if isinstance(mentions, list) and publisher.account in mentions:
        trigger = "verified_mention"
        labels = incoming.get("mention_names")
        text = _strip_native_bot_prefix(raw_text, publisher.account, labels)
        removed_prefix = text != raw_text
        unmatched_prefix = bool(labels and not removed_prefix and raw_text.startswith(("@", "＠")))
    elif root != "0":
        parent = incoming["parent"]
        if parent == reply:
            return None
        direct_lookup = intent if root == parent else replace(intent, root=root, parent=parent)
        original = await publisher.read_public(direct_lookup, parent)
        if (not public_comment_point(original, intent, parent, "0" if root == parent else root)
                or original["author"] != publisher.account):
            return None
        trigger = "direct_reply"
        if include_parent:
            previous = original.get("body")
            if (isinstance(previous, str) and previous.strip()
                    and not sensitive_information(previous) and "://" not in previous):
                parent_text = previous.strip()[:300]
    else:
        return None
    return {"comment_id": reply, "thread_root": reply if root == "0" else root, "trigger": trigger,
            "published_at": incoming["created"], "text": text.strip()[:300], "truncated": len(raw_text) > 300,
            **({"native_prefix_removed": True} if removed_prefix else {}),
            **({"native_prefix_unmatched": True} if unmatched_prefix else {}),
            **({"public_parent_comment": parent_text} if parent_text else {})}


async def revalidate_reply_candidate(publisher, intent, proof):
    """Recheck the initial notice against exact public evidence before a policy write."""
    if not isinstance(proof, dict) or not isinstance(proof.get("candidate"), dict):
        return False
    try:
        async with asyncio.timeout(22):
            verified = await _verified_candidate(
                publisher, intent, proof.get("notice"), int(time.time()),
                include_parent="public_parent_comment" in proof["candidate"],
            )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False
    return verified is not None and verified == proof["candidate"]


def _reply_publisher():
    cli = Path(os.getenv("FFA_BILI_WHALE_CLI") or "")
    if not cli.is_absolute() or cli.name != "bili.mjs" or not cli.is_file():
        raise ValueError("Fixed BiliWhale tool unavailable")
    return WhaleCommentPublisher(cli.parent, os.getenv("FFA_BILI_WHALE_PROFILE_DIR") or "",
                                 os.getenv("FFA_BILI_BOT_UID") or "")


async def account_reply_notices():
    return await _finish_blocking_read(_notification_coordinates, _reply_publisher())


async def verify_account_notice(notice):
    reference = resolve(notice.get("uri", "")) if isinstance(notice, dict) else None
    if reference is None or reference.kind not in {"video", "dynamic"}:
        return None
    try:
        intent = CommentIntent(reference.url, notice.get("oid"), notice.get("type"), "read-only")
        public = json.loads(await read_target(reference.url, public_only=True))
        metadata = public.get("metadata", {})
        coordinates = ({"oid": metadata.get("aid"), "type": 1} if reference.kind == "video"
                       else metadata.get("comment_target", {}))
        if (public.get("source", {}).get("url") != reference.url or public.get("authentication") != "anonymous"
                or coordinates != {"oid": intent.oid, "type": intent.comment_type}):
            return None
        clean_notice = {name: notice.get(name) for name in ("reply", "root", "author", "time")}
        candidate = await _verified_candidate(_reply_publisher(), intent, clean_notice, int(time.time()),
                                               include_parent=True)
    except (TypeError, OSError, ValueError, subprocess.TimeoutExpired):
        return None
    if candidate is None:
        return None
    proof = {"target": reference.url, "author": metadata.get("author_id"), "oid": intent.oid,
             "comment_type": intent.comment_type, "candidate": candidate, "notice": clean_notice}
    title = metadata.get("title")
    if isinstance(title, str) and title.strip() and not sensitive_information(title):
        proof["public_title"] = title.strip()[:150]
    return proof


async def read_reply_candidates(target, *, oid, comment_type, include_proof=False):
    try:
        intent = CommentIntent(target, oid, comment_type, "read-only")
        publisher = _reply_publisher()
        async with asyncio.timeout(34):
            coordinates = await _finish_blocking_read(_notification_coordinates, publisher, intent)
            items = {}
            proofs = {}
            now = int(time.time())
            for row in coordinates:
                candidate = await _verified_candidate(publisher, intent, row, now, include_parent=include_proof)
                if candidate is not None:
                    ident = candidate["comment_id"]
                    items.setdefault(ident, {key: value for key, value in candidate.items()
                                             if key != "public_parent_comment"})
                    if include_proof:
                        proofs.setdefault(ident, {"notice": row, "candidate": candidate})
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {"status": "unavailable", "reason": "无法核验 Bot 通知及对应的公开评论"}
    return {
        "status": "sampled" if items else "empty_snapshot",
        "purpose": "reply_candidates",
        "source": asdict(resolve(intent.target)),
        "comment_target": {"oid": intent.oid, "type": intent.comment_type},
        "items": list(items.values()),
        **({"proofs": list(proofs.values())} if include_proof else {}),
        "coverage": "最多核验两条近 24 小时候选。只取公开回读正文。结果不代表全部通知。",
    }
