"""Bounded projection of a creator's publicly reachable activity references."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import urlsplit

from fat_fish.external_platform.bili_read_access import discovery_environment
from fat_fish.external_platform.tool_scratch import tool_scratch
from fat_fish.memory.experience import contains_secret
from fat_fish.integrations.bilibili_read import (
    BiliTrafficPaused, _finish_blocking_read, _run_read_process, resolve,
)


_UID = re.compile(r"[1-9][0-9]{0,23}")
_ACTIVITY_TYPE = re.compile(r"DYNAMIC_TYPE_[A-Z_]{1,30}")
_OFFSET = re.compile(r"[A-Za-z0-9_-]{1,128}")
MAX_CREATOR_PAGES = 3
_UNAVAILABLE_ACTIVITY = {
    "rate_limited": "B 站暂时限制了空间动态读取，请稍后重试，也可直接打开作者主页。",
    "paused": "当前已暂停 B 站空间动态读取，请稍后重试。",
    "login_required": "B 站要求登录后才能读取这份空间动态。可以在 B 站打开作者主页查看。",
    "restricted": "B 站限制了当前的空间动态读取。可以在 B 站打开作者主页查看。",
    "unavailable": "公开活动列表暂不可读。",
}


def valid_creator_offset(value):
    return isinstance(value, str) and _OFFSET.fullmatch(value) is not None


def creator_space_uid(target):
    try:
        url = urlsplit(target)
        match = re.fullmatch(r"/([1-9][0-9]{0,23})(?:/dynamic)?/?", url.path)
        if (url.scheme in {"https", "http"} and url.hostname == "space.bilibili.com" and not url.username
                and not url.password and url.port is None and match):
            return match[1]
    except ValueError:
        pass
    return None


def creator_reference_uid(target):
    if not isinstance(target, str):
        return None
    return target if _UID.fullmatch(target) else creator_space_uid(target)


def _creator_name(value):
    if not isinstance(value, str) or contains_secret(value) or "://" in value:
        return ""
    return " ".join("".join(char for char in value if char.isprintable()).split())[:64]


def _read(creator, offset=None):
    cli = Path(os.getenv("FFA_BILI_WHALE_CLI") or "")
    if not cli.is_absolute() or cli.name != "bili.mjs" or not cli.is_file():
        raise ValueError("Fixed BiliWhale tool unavailable")
    bridge = Path(__file__).with_name("bili_creator_activity.mjs")
    with tool_scratch("ffa-bili-creator-") as directory:
        command = ["node", str(bridge), str(cli.parent), creator]
        if offset is not None:
            command.append(offset)
        result = _run_read_process(command, cwd=directory, env=discovery_environment(directory))
    if result.returncode or not 0 < len(result.stdout) <= 4096:
        raise OSError("Creator activity unavailable")
    value = json.loads(result.stdout)
    if not isinstance(value, dict) or value.get("creator") != creator:
        raise ValueError("Creator activity identity mismatch")
    return value


async def read_creator_activity(creator, *, source_name=None, offsets=(), previous_urls=()):
    if not isinstance(creator, str) or not _UID.fullmatch(creator):
        raise ValueError("Invalid Bilibili creator UID")
    profile = {"id": creator, "url": "https://space.bilibili.com/" + creator}
    if name := _creator_name(source_name):
        profile["name"] = name
    if len(offsets) >= MAX_CREATOR_PAGES or any(not valid_creator_offset(item) for item in offsets):
        raise ValueError("Invalid creator activity continuation")
    page = len(offsets) + 1
    batch = "首批" if page == 1 else f"第 {page} 批"
    pagination = {"mode": "first_batch" if page == 1 else "continuation", "page": page,
                  "continuation": "unverified"}

    def unavailable(reason):
        return {"status": "partial" if source_name else "unavailable", "creator": profile,
                "activity_status": "unavailable", "activity_failure": reason, "pagination": pagination,
                "items": [], "coverage": _UNAVAILABLE_ACTIVITY[reason]}

    try:
        value = await (_finish_blocking_read(_read, creator, offsets[-1]) if offsets
                       else _finish_blocking_read(_read, creator))
        if isinstance(value.get("error"), str) and value["error"] in _UNAVAILABLE_ACTIVITY:
            return unavailable(value["error"])
        if name := _creator_name(value.get("name")):
            profile["name"] = name
        rows = value.get("rows")
        if not isinstance(rows, list) or len(rows) > 6:
            raise ValueError("Invalid activity results")
        received, examined = value.get("received"), value.get("examined")
        if received is not None or examined is not None:
            if (type(received) is not int or type(examined) is not int
                    or not len(rows) <= examined <= min(30, received) <= 30 or received > 262_144):
                raise ValueError("Invalid creator activity coverage")
            pagination.update(received=received, examined=examined, sample_limited=examined < received)
        offset = value.get("next_offset")
        if value.get("has_more") is False:
            pagination["continuation"] = "end"
        elif value.get("has_more") is True:
            if page == MAX_CREATOR_PAGES:
                pagination["continuation"] = "limit"
            elif valid_creator_offset(offset) and offset not in offsets:
                pagination["continuation"] = "available"
        entries = {}
        for item in rows:
            if (not isinstance(item, dict) or not isinstance(item.get("id"), str)
                    or not re.fullmatch(r"[1-9][0-9]{0,23}", item["id"])):
                continue
            reference = resolve("https://www.bilibili.com/opus/" + item["id"])
            at, kind = item.get("published_at"), item.get("type")
            valid_kind = type(kind) is int or (isinstance(kind, str) and bool(_ACTIVITY_TYPE.fullmatch(kind)))
            if (reference and reference.url not in previous_urls
                    and type(at) is int and 0 < at < 4102444800 and valid_kind):
                entry = {"url": reference.url, "published_at": at, "platform_type": kind}
                bvid = item.get("bvid")
                if kind == "DYNAMIC_TYPE_AV" and isinstance(bvid, str) and re.fullmatch(r"BV[A-Za-z0-9]{10}", bvid):
                    entry["video_url"] = "https://www.bilibili.com/video/" + bvid
                entries.setdefault(reference.url, entry)
    except BiliTrafficPaused:
        return unavailable("paused")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return unavailable("unavailable")
    if entries:
        status = "sampled"
        coverage = f"只显示{batch}可核验的公开活动链接。未读取正文。"
        if pagination.get("sample_limited"):
            coverage += f"{batch}中还有条目未检查。"
    elif received == 0:
        status = "empty_first_batch" if page == 1 else "empty_batch"
        coverage = f"{batch}返回空列表。"
        if pagination["continuation"] == "unverified":
            coverage += "无法判断该创作者是否还有更早的动态。"
    else:
        status = "no_verified_items"
        coverage = f"{batch}未取得新的可核验公开活动链接。"
    result = {"status": "partial", "creator": profile, "items": list(entries.values()),
              "activity_status": status, "pagination": pagination, "coverage": coverage}
    if pagination["continuation"] == "available":
        result["creator_continuation"] = {
            "offsets": [*offsets, offset],
            "previous_urls": [*previous_urls, *entries],
        }
    return result


def format_creator_activity(result):
    profile = result["creator"]
    name = profile.get("name") or "B 站创作者"
    lines = [f"{name} · UID {profile['id']}", profile["url"]]
    if source := result.get("anchor"):
        lines.append("来源：" + source)
    labels = {"DYNAMIC_TYPE_AV": "视频动态", "DYNAMIC_TYPE_WORD": "文字动态",
              "DYNAMIC_TYPE_DRAW": "图文动态", "DYNAMIC_TYPE_ARTICLE": "专栏动态",
              "DYNAMIC_TYPE_FORWARD": "转发动态"}
    for item in result["items"]:
        date = datetime.fromtimestamp(item["published_at"], timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
        lines.append(f"{date} · {labels.get(item['platform_type'], '公开动态')}\n" + item["url"])
        if video := item.get("video_url"):
            lines[-1] += "\n关联视频：" + video
    lines.append(result["coverage"])
    continuation = result.get("pagination", {}).get("continuation")
    if continuation == "available":
        lines.append("可用 /bili creator next 查询下一批活动。")
    elif continuation == "unverified":
        lines.append("后续分页暂不可用。")
    elif continuation == "limit":
        lines.append("已达到三批查询上限。")
    if result["items"]:
        lines.append("需要阅读某条动态时，请发送链接并说明要阅读。")
    return "\n\n".join(lines)
