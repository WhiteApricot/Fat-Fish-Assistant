"""Revalidate a selected public dynamic comment before reading its replies."""
import asyncio
from dataclasses import asdict
import json
import re

from . import bilibili_read


async def read_dynamic_thread(target: str, root: str, *, allowed) -> str:
    """Return only the selected root and its first public reply page."""
    reference = bilibili_read.resolve(target)
    if (reference is None or reference.kind != "dynamic" or not isinstance(root, str)
            or not re.fullmatch(r"[1-9][0-9]{0,23}", root)):
        raise ValueError("Invalid dynamic comment target")

    async def check():
        if not await asyncio.to_thread(allowed):
            raise PermissionError("Dynamic read authorization changed")

    source = asdict(reference)

    def unavailable(reason, status="unavailable"):
        return json.dumps({"source": source, "status": "unavailable",
                           "thread": {"status": status, "reason": reason}}, ensure_ascii=False)

    await check()
    dynamic = json.loads(await bilibili_read.read_target(
        reference.url, public_only=True, include_comments=True))
    await check()
    if (dynamic.get("source") != source or dynamic.get("authentication") != "anonymous"
            or dynamic.get("status") not in {"complete", "partial"}):
        return unavailable("这次未能核验原动态的公开资料。")
    comments = dynamic.get("comments") or {}
    if comments.get("status") == "blocked":
        return unavailable("B 站当前限制公开评论读取。", "blocked")
    coordinates = dynamic.get("metadata", {}).get("comment_target")
    if (not isinstance(coordinates, dict) or comments.get("comment_target") != coordinates
            or comments.get("authentication") != "anonymous"
            or type(coordinates.get("type")) is not int or coordinates["type"] not in (11, 17)
            or not isinstance(coordinates.get("oid"), str)
            or not re.fullmatch(r"[1-9][0-9]{0,23}", coordinates["oid"])):
        return unavailable("这次无法核验动态评论区。", "target_unverified")
    matches = [row for row in comments.get("items", ()) if row.get("id") == root]
    if comments.get("status") != "sampled" or len(matches) != 1:
        return unavailable("这次公开热评中未找到原评论，无法确认它的回复。", "target_unverified")
    # A count alone does not establish that a reply is currently visible.
    thread = await bilibili_read.read_target_thread(
        reference.url, coordinates["oid"], root, page=1, comment_type=coordinates["type"])
    await check()
    items = thread.get("items")
    if (thread.get("source") != source or thread.get("comment_target") != coordinates
            or thread.get("authentication") != "anonymous" or thread.get("root") != root
            or thread.get("page") != 1 or not isinstance(items, list)
            or thread.get("status") != ("sampled" if items else "empty_page")):
        return unavailable("未能核验这条评论的公开回复页，无法确认是否有人回复。")
    return json.dumps({
        "source": source, "status": "partial", "authentication": "anonymous",
        "visibility": "public", "transport_authentication": thread.get("transport_authentication", "anonymous"),
        "comments": {"status": "sampled", "items": matches,
                     "transport_authentication": comments.get("transport_authentication", "anonymous")},
        "thread": {key: thread[key] for key in ("status", "items", "page", "root", "collected_at",
                                                  "transport_authentication", "visibility")
                   if key in thread},
    }, ensure_ascii=False)
