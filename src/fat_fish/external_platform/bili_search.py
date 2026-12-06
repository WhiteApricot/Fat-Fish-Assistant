"""Typed candidate search for public Bilibili videos."""

import html
import json
import os
from pathlib import Path
import re
import subprocess

from fat_fish.integrations.bilibili_read import _finish_blocking_read, _run_read_process, whale_tool_environment
from fat_fish.memory.experience import contains_secret


def public_query(value):
    if (not isinstance(value, str) or not value.strip() or len(value.encode()) > 240
            or "://" in value or contains_secret(value) or any(ord(char) < 32 for char in value)):
        raise ValueError("Only bounded public search keywords are accepted")
    return value.strip()


def project_candidates(document, page):
    if (not isinstance(document, dict) or type(document.get("page")) is not int or document["page"] != page
            or not isinstance(document.get("rows"), list) or len(document["rows"]) > 30):
        return None

    def plain(value):
        text = html.unescape(re.sub(r"<[^>]*>", "", str(value or "")))
        return text[:240] if not contains_secret(text) else ""

    candidates = {}
    for row in document["rows"]:
        if not isinstance(row, dict) or row.get("type") != "video":
            continue
        bvid = row.get("bvid")
        if not isinstance(bvid, str) or not re.fullmatch(r"BV[A-Za-z0-9]{10}", bvid):
            continue
        title = plain(row.get("title"))
        if title:
            candidates.setdefault(bvid, {"kind": "video", "url": f"https://www.bilibili.com/video/{bvid}/",
                                         "title": title, "author": plain(row.get("author")),
                                         "duration": plain(row.get("duration"))})
    return {"status": "candidates" if candidates else "empty_page", "page": page,
            "items": list(candidates.values())[:8], "truncated": len(candidates) > 8}


async def search_videos(query, page=1):
    query = public_query(query)
    if type(page) is not int or not 1 <= page <= 3:
        raise ValueError("Unsupported search page")

    def search():
        cli = Path(os.getenv("FFA_BILI_WHALE_CLI") or "")
        profile = Path(os.getenv("FFA_BILI_WHALE_PROFILE_DIR") or "")
        account = os.getenv("FFA_BILI_BOT_UID", "")
        if (cli.name != "bili.mjs" or not cli.is_absolute() or not cli.is_file()
                or not profile.is_absolute() or not (profile / ".bili-ai" / "credentials.json").is_file()
                or not re.fullmatch(r"[1-9][0-9]{0,23}", account)):
            return None
        bridge = Path(__file__).with_name("bili_search.mjs")
        run = _run_read_process(["node", str(bridge), str(cli.parent), account, str(page), query],
                                cwd=cli.parent, env=whale_tool_environment(profile))
        if run.returncode or not 0 < len(run.stdout) < 65536:
            return None
        return project_candidates(json.loads(run.stdout), page)

    try:
        result = await _finish_blocking_read(search)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        result = None
    return result or {"status": "unavailable", "reason": "搜索失败或 Bot 身份未完成核验"}
