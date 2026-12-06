"""Bounded projection of a creator's publicly reachable activity references."""

import json
import os
from pathlib import Path
import re
import subprocess

from fat_fish.external_platform.tool_scratch import tool_scratch
from fat_fish.integrations.bilibili_read import (
    _finish_blocking_read, _run_read_process, resolve, whale_public_tool_environment,
)


def _read(creator):
    cli = Path(os.getenv("FFA_BILI_WHALE_CLI") or "")
    if not cli.is_absolute() or cli.name != "bili.mjs" or not cli.is_file():
        raise ValueError("Fixed BiliWhale tool unavailable")
    bridge = Path(__file__).with_name("bili_creator_activity.mjs")
    with tool_scratch("ffa-bili-creator-") as directory:
        result = _run_read_process(["node", str(bridge), str(cli.parent), creator],
                                   cwd=directory, env=whale_public_tool_environment(directory))
    if result.returncode or not 0 < len(result.stdout) <= 4096:
        raise OSError("Creator activity unavailable")
    value = json.loads(result.stdout)
    if not isinstance(value, dict) or value.get("creator") != creator:
        raise ValueError("Creator activity identity mismatch")
    return value


async def read_creator_activity(creator):
    if not isinstance(creator, str) or not re.fullmatch(r"[1-9][0-9]{0,23}", creator):
        raise ValueError("Invalid Bilibili creator UID")
    try:
        value = await _finish_blocking_read(_read, creator)
        rows = value.get("rows")
        if not isinstance(rows, list) or len(rows) > 6:
            raise ValueError("Invalid activity results")
        entries = {}
        for item in rows:
            if (not isinstance(item, dict) or not isinstance(item.get("id"), str)
                    or not re.fullmatch(r"[1-9][0-9]{0,23}", item["id"])):
                continue
            reference = resolve("https://www.bilibili.com/opus/" + item["id"])
            at, kind = item.get("published_at"), item.get("type")
            if reference and type(at) is int and at > 0 and type(kind) is int:
                entries.setdefault(reference.url, {"url": reference.url, "published_at": at, "platform_type": kind})
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {"status": "unavailable", "reason": "创作者公开活动未能核验"}
    return {
        "status": "partial",
        "creator": {"id": creator, "url": "https://space.bilibili.com/" + creator},
        "items": list(entries.values()),
        "coverage": "只保留首批已核验的公开活动链接。未读取正文，空结果无法证明创作者没有公开活动。",
    }
