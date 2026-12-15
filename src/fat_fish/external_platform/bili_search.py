"""Typed candidate search for public Bilibili videos."""

import html
import json
import os
from pathlib import Path
import re
import subprocess
import unicodedata

from fat_fish.integrations.bilibili_read import (
    BiliTrafficPaused, MAX_PUBLIC_SUBTITLE_TOTAL_SECONDS, _check_bili_cooldown, _finish_blocking_read,
    _run_read_process, read_public_video, resolve,
    whale_tool_environment,
)
from fat_fish.external_platform.bili_read_access import VerificationError, discovery_environment, read_access
from fat_fish.external_platform.tool_scratch import tool_scratch
from fat_fish.memory.experience import contains_secret


MAX_SEARCH_PAGE = 3
SEARCH_TIMEOUT_SECONDS = 20
RETRYABLE_SEARCH_ERRORS = frozenset({"tool_unavailable", "tool_timeout"})
_SEARCH_FAILURES = {
    "bot_auth": "请先在 DeepSeek Harness 的 Bilibili 设置中登录肥鱼助手账号。",
    "bot_mismatch": "当前登录的 B 站账号与肥鱼助手设置中的账号不同。",
    "action_required": "B 站需要重新登录或验证账号，搜索已暂停。",
    "rate_limited": "B 站暂时限制了搜索，请稍后再试。",
    "platform_rejected": "B 站拒绝了本次请求，未返回搜索结果。",
    "tool_unavailable": "B 站搜索工具暂不可用，未取得搜索结果。",
    "tool_timeout": "B 站搜索等待超时，未取得结果。可以让我重试这次搜索。",
}


async def login_status(authorize):
    """Return only a fixed status. The profile and platform response stay inside BiliWhale."""
    unknown = "这次无法核实肥鱼助手的 B 站登录状态。"
    limited = "B 站读取暂时受限，未能核实登录状态。"

    def settings():
        return tuple(os.getenv(k, "") for k in ("FFA_BILI_WHALE_CLI", "FFA_BILI_WHALE_PROFILE_DIR",
                                                "FFA_BILI_BOT_UID", "FFA_BILI_RUNTIME_DISABLED"))

    def check():
        if not authorize():
            raise PermissionError
        before = settings()
        executable, home, account, disabled = before
        cli, profile = Path(executable), Path(home)
        if disabled == "1":
            return "Bilibili 未启动，未核实登录状态。"
        if (not re.fullmatch(r"[1-9][0-9]{0,23}", account) or not profile.is_absolute()
                or not cli.is_absolute() or cli.name != "bili.mjs" or not cli.is_file()):
            return "肥鱼助手的 B 站账号或读取工具尚未配置完整，无法核实登录状态。"
        if not (profile / ".bili-ai" / "credentials.json").is_file():
            return "肥鱼助手当前没有可用的 B 站登录凭据。"
        try:
            run = _run_read_process(["node", str(Path(__file__).with_suffix(".mjs")), str(cli.parent),
                                     account, "login-status"], cwd=cli.parent,
                                    env=whale_tool_environment(profile), timeout=10)
        except BiliTrafficPaused:
            return limited
        except subprocess.TimeoutExpired:
            return "B 站登录核验超时，暂时无法确认登录状态。"
        except (OSError, ValueError):
            return unknown
        if not authorize():
            raise PermissionError
        if before != settings() or run.returncode:
            return unknown
        return {
            b"verified": "已实时核实，肥鱼助手的 B 站账号已登录，且与配置的账号一致。",
            b"bot_auth": "肥鱼助手的 B 站登录凭据不可用或登录已失效。",
            b"bot_mismatch": "当前登录的 B 站账号与肥鱼助手配置的账号不一致。",
            b"rate_limited": limited,
            b"action_required": "B 站要求重新登录或验证账号，暂时无法核实登录状态。",
        }.get(run.stdout, unknown)

    return await _finish_blocking_read(check)


def search_failure_message(error):
    default = "暂时没有可展示的 B 站搜索结果。"
    return _SEARCH_FAILURES.get(error, default) if isinstance(error, str) else default


def _search_unavailable(error="tool_unavailable"):
    return {"status": "unavailable", "error": error, "reason": _SEARCH_FAILURES[error]}


def format_search_result(result):
    if result.get("status") == "empty_page":
        return "这一页没有可展示的 B 站视频。"
    if result.get("status") != "candidates":
        return None
    page = result.get("page", 1)
    return format_video_candidates(result.get("items", ()), f"B 站搜索第 {page} 页，以下是候选。", page=page)


def format_video_candidates(items, heading, *, page=None):
    lines = [heading]

    def field(value, limit):
        if not isinstance(value, str) or contains_secret(value):
            return ""
        value = "".join(char for char in value if unicodedata.category(char) != "Cf")
        value = re.sub(r"https?://\S+", "[链接]", " ".join(value.split()), flags=re.I)
        return value[:limit]

    for item in items[:8]:
        if not isinstance(item, dict) or not isinstance(item.get("url"), str):
            continue
        reference = resolve(item["url"])
        title = field(item.get("title"), 95)
        if not title or not reference or reference.kind != "video" or not reference.native_id.startswith("BV"):
            continue
        detail = " · ".join(filter(None, (field(item.get("author"), 32), field(item.get("duration"), 12))))
        lines.append(f"{len(lines)}. {title}" + (f" · {detail}" if detail else "") + "\n" + reference.url)
    if len(lines) == 1:
        return "没有可展示的 B 站视频候选。"
    lines.append("想读其中一条，请发送它的链接并说明要阅读。")
    if type(page) is int and 1 <= page < MAX_SEARCH_PAGE:
        lines.append("查下一页可用 /bili results next。")
    return "\n\n".join(lines)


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
            views = row.get("views")
            candidates.setdefault(bvid, {"kind": "video", "url": f"https://www.bilibili.com/video/{bvid}/",
                                         "title": title, "author": plain(row.get("author")),
                                         "duration": plain(row.get("duration")),
                                         **({"views": views} if type(views) is int and views >= 0 else {})})
    return {"status": "candidates" if candidates else "empty_page", "page": page,
            "items": list(candidates.values())[:8], "truncated": len(candidates) > 8}


def within_exploration_read_budget(candidate):
    """Reject only unambiguous durations that exceed the total public subtitle budget."""
    duration = candidate.get("duration")
    if not isinstance(duration, str) or not re.fullmatch(r"[0-9]{1,4}:[0-5]?[0-9](?::[0-5]?[0-9])?", duration.strip()):
        return True
    seconds = 0
    for component in duration.strip().split(":"):
        seconds = seconds * 60 + int(component)
    return seconds <= MAX_PUBLIC_SUBTITLE_TOTAL_SECONDS


async def discover_videos(query, seen):
    """Reuse BiliWhale feed with FFA Bot topics and completed public reading IDs only."""
    query = public_query(query)

    def discover():
        cli = Path(os.getenv("FFA_BILI_WHALE_CLI") or "")
        profile = Path(os.getenv("FFA_BILI_WHALE_PROFILE_DIR") or "")
        account = os.getenv("FFA_BILI_BOT_UID", "")
        if (cli.name != "bili.mjs" or not cli.is_absolute() or not cli.is_file()
                or not (cli.parent / "commands" / "feed.mjs").is_file()
                or not profile.is_absolute() or not (profile / ".bili-ai" / "credentials.json").is_file()
                or not re.fullmatch(r"[1-9][0-9]{0,23}", account)):
            return None
        env = whale_tool_environment(profile)
        risk = {}
        try:
            with (profile / "dsh" / "bili-whale.config.json").open("rb") as stream:
                raw = stream.read(65_537)
            if len(raw) > 65_536:
                return None
            config = json.loads(raw)
            if not isinstance(config, dict) or not isinstance(config.get("risk", {}), dict):
                return None
            risk = config.get("risk", {})
        except FileNotFoundError:
            pass
        with tool_scratch("ffa-bili-feed-") as scratch:
            home = Path(scratch)
            config = home / "feed.json"
            config.write_text(json.dumps({"preferences": {"like": [query], "dislike": []}, "risk": risk},
                                         ensure_ascii=False),
                              encoding="utf-8")
            (home / "whale-diary.md").write_text("\n".join(seen), encoding="utf-8")
            env.update(HOME=str(home), USERPROFILE=str(home), DSH_HOME=str(home), BILI_WHALE_CONFIG=str(config))
            bridge = Path(__file__).with_name("bili_feed.mjs")
            result = _run_read_process(["node", str(bridge), str(cli.parent), str(profile), account, query],
                                       cwd=home, env=env, timeout=20)
        if result.returncode or not 0 < len(result.stdout) < 65_536:
            return None
        return project_candidates(json.loads(result.stdout), 1)

    try:
        if await _finish_blocking_read(read_access) == "anonymous":
            # The personal feed requires authentication. Use only public search candidates.
            result = await search_videos(query)
            if result.get("items"):
                result["items"] = [item for item in result["items"] if resolve(item["url"]).native_id not in seen]
            return result
        result = await _finish_blocking_read(discover)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        result = None
    return result or {"status": "unavailable", "reason": "暂时无法找到合适的内容或确认 B 站登录状态。"}


async def read_video_play_count(target):
    """Read the canonical video counter without opening subtitles or interaction endpoints."""
    reference = resolve(target)
    if reference is None or reference.kind != "video":
        return None

    def read():
        _check_bili_cooldown()
        try:
            result = read_public_video(reference, play_count_only=True)
        except BiliTrafficPaused:
            raise
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return None
        if result.get("failure_code") == "rate_limited":
            raise BiliTrafficPaused("Bilibili video metadata is temporarily restricted")
        return result.get("views")

    return await _finish_blocking_read(read)


async def search_videos(query, page=1):
    query = public_query(query)
    if type(page) is not int or not 1 <= page <= MAX_SEARCH_PAGE:
        raise ValueError("Unsupported search page")

    def search():
        cli = Path(os.getenv("FFA_BILI_WHALE_CLI") or "")
        if cli.name != "bili.mjs" or not cli.is_absolute() or not cli.is_file():
            return None
        bridge = Path(__file__).with_name("bili_search.mjs")
        with tool_scratch("ffa-bili-search-") as folder:
            env = discovery_environment(folder)
            account = env.get("FFA_DISCOVERY_READER_UID", "anonymous")
            run = _run_read_process(["node", str(bridge), str(cli.parent), account, str(page), query],
                                    cwd=folder, env=env, timeout=SEARCH_TIMEOUT_SECONDS)
        if run.returncode or not 0 < len(run.stdout) < 65536:
            return None
        document = json.loads(run.stdout)
        if isinstance(document, dict) and set(document) == {"page", "error"}:
            error = document["error"]
            if (type(document["page"]) is int and document["page"] == page
                    and isinstance(error, str) and error in _SEARCH_FAILURES):
                return _search_unavailable(error)
            return None
        return project_candidates(document, page)

    try:
        result = await _finish_blocking_read(search)
    except VerificationError as exc:
        return _search_unavailable(exc.code)
    except BiliTrafficPaused:
        return _search_unavailable("rate_limited")
    except subprocess.TimeoutExpired:
        return _search_unavailable("tool_timeout")
    except (OSError, ValueError):
        result = None
    return result or _search_unavailable()


def _read_related(reference):
    cli = Path(os.getenv("FFA_BILI_WHALE_CLI") or "")
    if not cli.is_absolute() or cli.name != "bili.mjs" or not cli.is_file():
        raise ValueError("Fixed BiliWhale tool unavailable")
    bridge = Path(__file__).with_name("bili_related_videos.mjs")
    with tool_scratch("ffa-bili-related-") as folder:
        result = _run_read_process(["node", str(bridge), str(cli.parent), reference.native_id],
                                   cwd=folder, env=discovery_environment(folder))
    if result.returncode or not 0 < len(result.stdout) <= 65_536:
        raise OSError("Related video candidates unavailable")
    document = json.loads(result.stdout)
    if not isinstance(document, dict) or document.get("anchor") != reference.native_id:
        raise ValueError("Related video anchor mismatch")
    candidates = project_candidates(document, 1)
    if candidates is None:
        raise ValueError("Invalid related video results")
    return {"status": "related", "anchor": reference.url, "items": [
        item for item in candidates["items"] if item["url"].rstrip("/") != reference.url
    ]}


async def related_videos(target):
    reference = resolve(target)
    if not reference or reference.kind != "video" or not reference.native_id.startswith("BV"):
        raise ValueError("Related videos require a canonical BV source")
    try:
        return await _finish_blocking_read(_read_related, reference)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {"status": "unavailable", "reason": "B 站相关视频暂不可用"}
