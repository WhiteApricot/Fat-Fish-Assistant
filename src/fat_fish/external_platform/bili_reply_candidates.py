"""Inspect recent Bot notifications by corroborating exact public thread coordinates."""

import asyncio
from dataclasses import asdict, replace
import json
import os
from pathlib import Path
import subprocess
import time

from fat_fish.external_platform.bili_comment_post import CommentIntent, WhaleCommentPublisher, public_comment_point
from fat_fish.integrations.bilibili_read import _finish_blocking_read, _run_read_process, resolve, whale_tool_environment
from fat_fish.memory.experience import sensitive_information


def _notification_coordinates(publisher, intent):
    bridge = Path(__file__).with_name("bili_reply_notifications.mjs")
    result = _run_read_process(
        ["node", str(bridge), str(publisher.tools), publisher.account, intent.oid, str(intent.comment_type)],
        cwd=publisher.tools, env=whale_tool_environment(publisher.profile),
    )
    if result.returncode or not 0 < len(result.stdout) <= 4096:
        raise OSError("Bilibili notifications unavailable")
    value = json.loads(result.stdout)
    if (not isinstance(value, dict) or value.get("bot") != publisher.account or value.get("oid") != intent.oid
            or type(value.get("type")) is not int or value["type"] != intent.comment_type
            or not isinstance(value.get("rows"), list) or len(value["rows"]) > 2):
        raise ValueError("Bilibili notification scope mismatch")
    return value["rows"]


async def _verified_candidate(publisher, intent, coordinates, now):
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
    if isinstance(mentions, list) and publisher.account in mentions:
        trigger = "verified_mention"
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
    else:
        return None
    return {"comment_id": reply, "thread_root": reply if root == "0" else root, "trigger": trigger,
            "published_at": incoming["created"], "text": text.strip()[:300], "truncated": len(text.strip()) > 300}


async def revalidate_reply_candidate(publisher, intent, proof):
    """Recheck the initial notice against exact public evidence before a policy write."""
    if not isinstance(proof, dict) or not isinstance(proof.get("candidate"), dict):
        return False
    try:
        async with asyncio.timeout(22):
            verified = await _verified_candidate(publisher, intent, proof.get("notice"), int(time.time()))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False
    return verified is not None and verified == proof["candidate"]


async def read_reply_candidates(target, *, oid, comment_type, include_proof=False):
    try:
        intent = CommentIntent(target, oid, comment_type, "read-only")
        cli = Path(os.getenv("FFA_BILI_WHALE_CLI") or "")
        if not cli.is_absolute() or cli.name != "bili.mjs" or not cli.is_file():
            raise ValueError("Fixed BiliWhale tool unavailable")
        publisher = WhaleCommentPublisher(cli.parent, os.getenv("FFA_BILI_WHALE_PROFILE_DIR") or "",
                                          os.getenv("FFA_BILI_BOT_UID") or "")
        async with asyncio.timeout(34):
            coordinates = await _finish_blocking_read(_notification_coordinates, publisher, intent)
            items = {}
            proofs = {}
            now = int(time.time())
            for row in coordinates:
                candidate = await _verified_candidate(publisher, intent, row, now)
                if candidate is not None:
                    ident = candidate["comment_id"]
                    items.setdefault(ident, candidate)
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
