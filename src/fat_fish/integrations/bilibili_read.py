"""Read-only Bilibili sources for the chat gateway."""
import asyncio
from collections import Counter
from contextlib import ExitStack
from dataclasses import asdict
from datetime import datetime, timezone
from functools import partial
from html.parser import HTMLParser
import json
from math import isfinite
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
from unicodedata import category
from urllib.error import HTTPError
from xml.etree import ElementTree
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from fat_fish.external_platform.gateway import ReadCapability, ReadReference as Reference
from fat_fish.external_platform.linux_tool_group import LinuxToolGroup
from fat_fish.external_platform.process_priority import ProcessCleanupUnconfirmed, background_argv
from fat_fish.external_platform.tool_scratch import tool_scratch


READ_CAPABILITIES = frozenset({ReadCapability.PUBLIC, ReadCapability.ACCOUNT})
SHORT_HOSTS = frozenset({"b23.tv", "bili2233.cn"})
MAX_PUBLIC_SUBTITLE_PART_SECONDS = 300
MAX_PUBLIC_SUBTITLE_TOTAL_SECONDS = 900
MAX_PUBLIC_SUBTITLE_PARTS = 4
BILI_READ_FAILURES = {
    "bot_auth": "肥鱼助手的 B 站账号尚未登录或登录已失效。请在 DeepSeek Harness 的「Bilibili → 账号」登录肥鱼助手账号后重试。",
    "bot_mismatch": "肥鱼助手当前登录的 B 站账号与设置中的账号不同。请在 DeepSeek Harness 的「Bilibili → 账号」核对。",
    "rate_limited": "B 站暂时限制了读取，请稍后重试。",
    "read_unavailable": "这次没能从 B 站拿到可用资料，请稍后重试。",
    "tool_unavailable": "这个视频暂时无法使用 B 站专用读取功能。",
}


def _video_failure(code):
    return {"status": "unavailable", "failure_code": code, "reason": BILI_READ_FAILURES[code]}


def evidence_collection_time():
    """Record when Core acquires source evidence in UTC."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def read_capability(reference):
    return ReadCapability.ACCOUNT if reference.kind == "video" else ReadCapability.PUBLIC


def resolve(url):
    try:
        link = urlsplit(url)
        if (link.scheme not in {"http", "https"} or link.hostname not in {"bilibili.com", "www.bilibili.com", "t.bilibili.com"}
                or link.username is not None or link.port not in {None, 80, 443}):
            return None
    except ValueError:
        return None
    if link.hostname == "t.bilibili.com":
        match = re.fullmatch(r"/(\d{1,24})/?", link.path)
        if match:
            return Reference("dynamic", match[1], f"https://www.bilibili.com/opus/{match[1]}")
        return None
    for kind, route, pattern in (
        ("dynamic", "opus", r"[0-9]{1,24}"),
        ("video", "video", r"(?:BV[A-Za-z0-9]{10}|av[0-9]{1,18})"),
        ("article", "read", r"cv[0-9]{1,18}"),
    ):
        match = re.fullmatch(f"/{route}/({pattern})/?", link.path)
        if match:
            native_id = match[1]
            return Reference(kind, native_id, f"https://www.bilibili.com/{route}/{native_id}")
    return None


def claims(url):
    try:
        return urlsplit(url).hostname in {"bilibili.com", "www.bilibili.com", "m.bilibili.com", "t.bilibili.com",
                                         *SHORT_HOSTS}
    except ValueError:
        return False


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Article(HTMLParser):
    """Recognize the legacy article body without treating a page shell as evidence."""

    BLOCKS = frozenset({"p", "br", "li", "blockquote", "h1", "h2", "h3", "h4", "h5", "h6",
                        "figcaption", "div", "section", "pre", "tr"})
    INERT = frozenset({"script", "style", "template", "noscript", "nav", "button", "form", "svg"})

    def __init__(self):
        super().__init__()
        self.body = False
        self.divs = 0
        self.ignored = 0
        self.ignored_tag = None
        self.closed = False
        self.fields = {}
        self.page_sources = set()
        self.pagination_hint = False
        self.prose_seen = False
        self.blocks = []
        self.images = 0
        self.image_entries = []
        self.duplicate_body = False

    def handle_starttag(self, tag, attrs):
        if self.ignored:
            self.ignored += tag == self.ignored_tag
            return
        if tag in self.INERT:
            self.ignored_tag = tag
            self.ignored = 1
            return
        fields = dict(attrs)
        relation = set((fields.get("rel") or "").lower().split())
        if tag in {"link", "a"} and relation & {"next", "prev"}:
            self.pagination_hint = True
        if not self.body and not self.closed:
            if tag == "meta":
                key = fields.get("property") or fields.get("name")
                value = fields.get("content")
                if key == "og:url" and value:
                    self.page_sources.add(value)
                elif key in {"og:title", "author", "article:published_time"} and value:
                    self.fields.setdefault(key, value[:400])
            elif tag == "link" and "canonical" in relation and fields.get("href"):
                self.page_sources.add(fields["href"])
        body_marker = tag == "div" and fields.get("id") == "read-article-holder"
        self.duplicate_body |= body_marker and (self.body or self.closed)
        if self.closed:
            return
        if tag == "div" and (self.body or body_marker):
            self.body = True
            self.divs += 1
        if self.body:
            if tag == "img":
                self.images += 1
                if len(self.image_entries) < 20:
                    alt = " ".join((fields.get("alt") or "").split())[:200]
                    self.image_entries.append({"index": self.images, "alt": alt or None})
                    # Keep a placeholder in source order even when there is no alternative text.
                    label = f"图片 {self.images}" + (f" 替代文本：{alt}" if alt else " 未读取")
                    self.blocks.append(f"\n[{label}]\n")
            elif tag in self.BLOCKS:
                self.blocks.append("\n")

    def handle_endtag(self, tag):
        if self.ignored:
            self.ignored -= tag == self.ignored_tag
            return
        if not self.body:
            return
        if tag in self.BLOCKS:
            self.blocks.append("\n")
        if tag == "div":
            self.divs -= 1
            if not self.divs:
                self.body = False
                self.closed = True

    def handle_data(self, data):
        if self.body and not self.ignored:
            self.prose_seen |= bool(data.strip())
            self.blocks.append(data)


def article_evidence(html, reference=None):
    article = Article()
    article.feed(html)
    article.close()
    if reference is not None:
        for url in article.page_sources:
            try:
                source = resolve(urljoin(reference.url, url))
            except ValueError:
                source = None
            if source != reference:
                return {"status": "unavailable", "reason": "专栏页面声明的来源与请求链接不一致"}
    lines = [" ".join(line.split()) for line in "".join(article.blocks).splitlines()]
    body = "\n".join(filter(None, lines))
    if article.duplicate_body:
        return {"status": "unavailable", "reason": "专栏页面包含多个正文容器，无法确定原文"}
    if not body:
        return {"status": "unavailable", "reason": "未识别到专栏正文，可能是新版页面或访问受限"}
    return {
        "status": "partial",
        "metadata": article.fields,
        "text": body[:12000],
        "body_text_available": article.prose_seen,
        "body_container_closed": article.closed,
        "source_identity": "matched_page_metadata" if reference and article.page_sources else "request_url_only",
        "pagination_hint": article.pagination_hint,
        "truncated": len(body) > 12000,
        "images_seen": article.images,
        "image_entries": article.image_entries,
        "image_entries_truncated": article.images > len(article.image_entries),
        "coverage": ("仅 HTML 正文提取，未验证原文完整性、分页或图片内容" if article.prose_seen
                     else "只取得图片位置和可能的替代文本，没有取得正文文字，未读取图片内容"),
    }


def _public_html(reference):
    _check_bili_cooldown()
    request = Request(reference.url, headers={"User-Agent": "Mozilla/5.0 FFA/1"})
    with build_opener(NoRedirect()).open(request, timeout=6) as response:
        return response.read(1_500_001)


def _session_html(reference):
    cli = Path(os.environ["FFA_BILI_WHALE_CLI"])
    profile = Path(os.environ["FFA_BILI_WHALE_PROFILE_DIR"])
    bridge = Path(__file__).parent.parent / "external_platform" / "bili_public_page.mjs"
    result = _run_read_process(["node", str(bridge), str(cli.parent), reference.kind, reference.native_id,
                                os.environ["FFA_BILI_BOT_UID"]], cwd=cli.parent, env=whale_tool_environment(profile))
    if result.returncode or not result.stdout or len(result.stdout) > 1_500_000:
        raise ValueError("Unable to verify Bilibili page")
    return result.stdout


def read_article(reference):
    from fat_fish.external_platform.bili_read_access import read_access

    authenticated = read_access() == "authenticated"
    html = _session_html(reference) if authenticated else _public_html(reference)
    if len(html) > 1_500_000:
        return {"status": "unavailable", "reason": "专栏页面超过读取上限"}
    result = article_evidence(html.decode("utf-8", "replace"), reference)
    if result.get("body_text_available"):
        result.update(transport_authentication="verified_bot" if authenticated else "anonymous", visibility="public")
    return result


class OpusState(HTMLParser):
    """Read one explicit state assignment from an inline script without running it."""

    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.in_script = False
        self.states = []

    def handle_starttag(self, tag, attrs):
        if tag == "script" and "src" not in dict(attrs):
            self.in_script = True

    def handle_endtag(self, tag):
        if tag == "script":
            self.in_script = False

    def handle_data(self, data):
        if self.in_script and (match := re.match(r"\s*window\.__INITIAL_STATE__\s*=\s*", data)):
            try:
                state, end = json.JSONDecoder().raw_decode(data, match.end())
            except (ValueError, RecursionError):
                return
            if data[end:].lstrip().startswith(";"):
                self.states.append(state)


_OPUS_TEXT_MODULES = {"MODULE_TYPE_AUTHOR": "module_author", "MODULE_TYPE_CONTENT": "module_content",
                      "MODULE_TYPE_STAT": "module_stat"}


def _opus_receipt_link(node):
    rich = node.get("rich")
    if (node.get("type") != "TEXT_NODE_TYPE_RICH" or not isinstance(rich, dict)
            or rich.get("type") != "RICH_TEXT_NODE_TYPE_WEB"
            or any(value is not None for key, value in node.items() if key not in {"type", "rich"})
            or any(rich.get(key) is not None for key in ("goods", "video", "emoji"))
            or rich.get("pics") not in (None, [])):
        return None
    original = rich.get("orig_text")
    if not isinstance(original, str) or rich.get("jump_url") != original:
        return None
    target = resolve(original)
    return original if target and target.url == original else None


def _public_opus_detail(reference, html, *, receipt_links=False, receipt_images=False):
    """Read exact public text and, only for image receipts, ordered picture metadata."""
    page = OpusState()
    page.feed(html)
    page.close()
    if len(page.states) != 1 or not isinstance(state := page.states[0], dict):
        return None
    detail = state.get("detail")
    fallback = state.get("fallback")
    if (state.get("id") != reference.native_id or state.get("isPreview") is not False
            or not isinstance(fallback, dict) or fallback.get("id") != ""
            or not isinstance(detail, dict) or set(detail) != {"id_str", "type", "basic", "modules"}
            or detail.get("id_str") != reference.native_id
            or type(detail.get("type")) is not int or detail["type"] != 0):
        return None
    rows = detail.get("modules")
    if not isinstance(rows, list) or len(rows) != len(_OPUS_TEXT_MODULES):
        return None
    modules = {}
    for row in rows:
        kind = row.get("module_type") if isinstance(row, dict) else None
        if (not isinstance(kind, str) or kind not in _OPUS_TEXT_MODULES or kind in modules
                or any(value is not None for key, value in row.items()
                       if key not in ("module_type", _OPUS_TEXT_MODULES[kind]))):
            return None
        modules[kind] = row.get(_OPUS_TEXT_MODULES[kind])
    author, body = modules["MODULE_TYPE_AUTHOR"], modules["MODULE_TYPE_CONTENT"]
    paragraphs = body.get("paragraphs") if isinstance(body, dict) and set(body) == {"paragraphs"} else None
    if (not isinstance(author, dict) or not _public_creator(author.get("mid"))["author_id"]
            or not dynamic_timestamp(author.get("pub_ts")) or not isinstance(paragraphs, list)
            or not 1 <= len(paragraphs) <= 40):
        return None
    lines = []
    pictures = []
    linked = False
    for paragraph in paragraphs:
        if (receipt_images and isinstance(paragraph, dict) and type(paragraph.get("para_type")) is int
                and paragraph["para_type"] == 2):
            if any(value is not None for key, value in paragraph.items()
                   if key not in {"para_type", "align", "format", "pic"}):
                return None
            gallery = paragraph.get("pic")
            entries = gallery.get("pics") if isinstance(gallery, dict) and not set(gallery) - {"pics", "style"} else None
            if (not isinstance(entries, list) or not 1 <= len(entries) <= 3 - len(pictures)
                    or any(not isinstance(image, dict) for image in entries)):
                return None
            pictures.extend({key: image.get(key) for key in ("url", "width", "height")} for image in entries)
            continue
        if (not isinstance(paragraph, dict) or type(paragraph.get("para_type")) is not int
                or paragraph["para_type"] != 1 or any(value is not None for key, value in paragraph.items()
                    if key not in {"para_type", "align", "format", "text"})):
            return None
        block = paragraph.get("text")
        nodes = block.get("nodes") if isinstance(block, dict) and set(block) == {"nodes"} else None
        if not isinstance(nodes, list) or not 1 <= len(nodes) <= 100:
            return None
        words = []
        for node in nodes:
            if receipt_links and isinstance(node, dict) and (link := _opus_receipt_link(node)):
                words.append(link)
                linked = True
                continue
            if (not isinstance(node, dict) or node.get("type") != "TEXT_NODE_TYPE_WORD"
                    or any(value is not None for key, value in node.items() if key not in {"type", "word"})):
                return None
            word = node.get("word")
            text = word.get("words") if isinstance(word, dict) else None
            if not isinstance(text, str):
                return None
            words.append(text)
        lines.append("".join(words))
    content = "\n".join(lines)
    if not content.strip() or len(content.encode()) > 8_000 or (receipt_images and not pictures):
        return None
    projected = {"id_str": reference.native_id, "type": "DYNAMIC_TYPE_WORD", "basic": detail.get("basic"),
                 "modules": {"module_author": author, "module_dynamic": {"desc": {"text": content}}}}
    source = "public_page_canonical_links" if linked else "public_page_plain_text"
    if receipt_images:
        projected["type"] = "DYNAMIC_TYPE_DRAW"
        projected["modules"]["module_dynamic"]["major"] = {
            "type": "MAJOR_TYPE_DRAW", "draw": {"items": pictures},
        }
        source = "public_page_image_receipt"
    return {"code": 0, "data": {"item": projected}, "readback_source": source}


def _opus_evidence(reference, detail):
    result = dynamic_evidence(reference, detail) if detail is not None else None
    if result is None or result["status"] != "complete":
        return None
    return {**result, "body_field": "public_page_plain_text",
            "coverage": "公开页面的完整纯文字正文。互动区未纳入阅读。"}


def public_opus_evidence(reference, html):
    return _opus_evidence(reference, _public_opus_detail(reference, html))


def read_public_opus_detail(reference, receipt_links=False, *, receipt_images=False):
    html = _public_html(reference)
    if len(html) > 1_500_000:
        return None
    return _public_opus_detail(reference, html.decode("utf-8", "strict"),
                               receipt_links=receipt_links, receipt_images=receipt_images)


def read_public_opus(reference):
    return _opus_evidence(reference, read_public_opus_detail(reference))


def public_dynamic_access(item):
    """A successful Bot read alone does not prove that other readers have access."""
    if not isinstance(item, dict):
        return False
    basic = item.get("basic")
    return (isinstance(basic, dict) and isinstance(item.get("modules"), dict)
            and item.get("visible") is True and basic.get("is_only_fans") is False
            and basic.get("in_audit") is False and not basic.get("is_private")
            and not item.get("is_private") and not item.get("is_preview")
            and not item["modules"].get("module_tag"))


def dynamic_evidence(reference, response):
    def mapping(parent, key):
        child = parent.get(key) if isinstance(parent, dict) else None
        return child if isinstance(child, dict) else {}

    item = mapping(mapping(response, "data"), "item")
    if (not isinstance(response, dict) or type(response.get("code")) is not int
            or response["code"] != 0 or item.get("id_str") != reference.native_id):
        return {"status": "unavailable", "reason": "工具未返回与请求匹配的动态"}
    modules = mapping(item, "modules")
    author = mapping(modules, "module_author")
    dynamic = mapping(modules, "module_dynamic")
    major = mapping(dynamic, "major")
    opus = mapping(major, "opus")
    basic = mapping(item, "basic")
    comment_oid = basic.get("comment_id_str")
    comment_type = basic.get("comment_type")
    comment_target = None
    if (isinstance(comment_oid, str) and re.fullmatch(r"[1-9][0-9]{0,23}", comment_oid)
            and type(comment_type) is int and comment_type in {11, 17}):
        comment_target = {"oid": comment_oid, "type": comment_type}
    body = mapping(dynamic, "desc").get("text")
    body_field = "desc.text" if isinstance(body, str) and body.strip() else None
    if body_field is None:
        body = mapping(opus, "summary").get("text")
        body_field = "major.opus.summary.text" if isinstance(body, str) and body.strip() else None
    body = body if body_field else ""
    creator = _public_creator(author.get("mid"))
    images = mapping(major, "draw").get("items")
    if not isinstance(images, list) or not images:
        images = opus.get("pics")
    complete = (item.get("type") == "DYNAMIC_TYPE_WORD" and body_field == "desc.text"
                and 0 < len(body) <= 12000 and dynamic.get("major") is None
                and dynamic.get("additional") is None and not item.get("orig"))
    return {
        "status": "complete" if complete else "partial",
        "metadata": {
            "type": item.get("type"), "author": author.get("name"), **creator,
            "published": author.get("pub_time"), "published_at": dynamic_timestamp(author.get("pub_ts")),
            "media_type": major.get("type"),
            "comment_target": comment_target,
        },
        "text": body[:12000],
        "body_available": bool(body),
        "body_field": body_field,
        "images_seen": len(images) if isinstance(images, list) and images else None,
        "truncated": len(body) > 12000,
        "coverage": ("匿名详情提供完整文字正文。互动区未纳入阅读。" if complete else
                     "仅匿名详情的文本与图片条目数。摘要字段、不可用正文和图片内容均未视为完整阅读。"),
        "authentication": "anonymous",
    }


def _public_creator(value):
    uid = str(value)
    if not re.fullmatch(r"[1-9][0-9]{0,23}", uid):
        return {"author_id": None, "author_url": None}
    return {"author_id": uid, "author_url": f"https://space.bilibili.com/{uid}"}


def dynamic_timestamp(value):
    if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,11}", value):
        value = int(value)
    return value if type(value) is int and 0 < value <= 253402300799 else None


_SENSITIVE_URL = re.compile(r"https?://\S*[?&](?:auth_key|token|sign|signature|access_key)=\S+", re.I)


def video_evidence(output):
    """Project fixed-version metadata and subtitle samples without signed media URLs."""
    header = re.search(
        r"(?m)^=== 元信息 ===\r?\n  ([^\r\n]+)\r?\n  UP (.*?) \| (.*?) \| (\d+)s \| 发布 ([^\r\n]+)",
        output,
    )
    if not header:
        return {"status": "unavailable", "reason": "工具未确认视频元数据"}
    description = re.search(r"(?m)^  简介原文:\r?\n((?:    [^\r\n]*\r?\n)*)", output)
    cid = re.search(r"(?m)^  aid=(\d+) cid=(\d+)", output)
    track = re.search(r"字幕行数=(\d+)（轨道 ([A-Za-z0-9-]+)）", output)
    cues = [
        {"start_seconds": float(match[1]), "text": match[2][:400]}
        for match in re.finditer(r"(?m)^    \[(\d+(?:\.\d+)?)s\] ([^\r\n]*)", output)
    ][:40]
    body = "\n".join(line[4:] for line in description[1].splitlines()) if description else ""
    # Signed subtitle and media URLs are printed by the upstream CLI. Never project them.
    body = _SENSITIVE_URL.sub("[已隐藏授权链接]", body)
    for cue in cues:
        cue["text"] = _SENSITIVE_URL.sub("[已隐藏授权链接]", cue["text"])
    return {
        "status": "partial",
        "metadata": {
            "title": header[1][:400], "author": header[2][:400], "category": header[3][:100],
            "duration_seconds": int(header[4]), "published": header[5][:100],
            "aid": cid[1] if cid else None, "first_cid": cid[2] if cid else None,
        },
        "description": body[:5000],
        "subtitles": {"language": track[2] if track else None,
                      "total_lines": int(track[1]) if track else None, "sample": cues},
        "coverage": "固定版检查首分 P，只提供字幕起点样本；没有轨道或样本不证明视频不存在字幕。未验证完整分 P、评论及媒体。",
    }


def video_metadata(reference, document, tags):
    if not isinstance(document, dict) or type(document.get("code")) is not int or document["code"] != 0:
        return None
    video = document.get("data")
    if not isinstance(video, dict) or video.get("bvid") != reference.native_id:
        return None
    owner = video.get("owner")
    pages = video.get("pages")
    basic = ("aid", "duration", "pubdate")
    if (any(type(video.get(field)) is not int or video[field] <= 0 for field in basic)
            or not isinstance(owner, dict) or not isinstance(owner.get("name"), str)
            or not isinstance(video.get("title"), str) or not isinstance(pages, list) or not pages):
        return None
    parts = []
    for index, item in enumerate(pages[:100], 1):
        if (not isinstance(item, dict) or item.get("page") != index or type(item.get("cid")) is not int
                or item["cid"] <= 0 or type(item.get("duration")) is not int or item["duration"] < 0
                or not isinstance(item.get("part"), str)):
            return None
        parts.append({"number": index, "cid": str(item["cid"]), "duration_seconds": item["duration"],
                      "title": item["part"][:240]})
    labels = None
    if isinstance(tags, dict) and tags.get("code") == 0 and isinstance(tags.get("data"), list):
        labels = [item["tag_name"][:120] for item in tags["data"][:30]
                  if isinstance(item, dict) and isinstance(item.get("tag_name"), str)]
    return {"title": video["title"][:400], "author": owner["name"][:400],
            **_public_creator(owner.get("mid")), "aid": str(video["aid"]), "first_cid": parts[0]["cid"],
            "duration_seconds": video["duration"], "published_at": video["pubdate"],
            "parts": parts, "part_count": len(pages), "tags": labels}


def _danmaku_hotspots(rows, duration):
    projected = [(int(stamp // 15) * 15, "".join(
        char for char in body.casefold() if not char.isspace() and category(char)[0] not in {"P", "S"}
    )) for stamp, body in rows]
    frequencies = Counter(label for _, label in projected)
    repeated = {label for label, count in frequencies.items() if count >= 20 and count * 10 > len(rows) * 3}
    ordinary = Counter(bucket for bucket, label in projected if label and label not in repeated)
    raw = Counter(bucket for bucket, _ in projected)
    return [
        {"start_seconds": start, "end_seconds": min(start + 15, duration or start + 15),
         "count": raw[start], "effective_count": ordinary[start]}
        for start in sorted(raw, key=lambda bucket: (-ordinary[bucket], bucket))[:5]
    ]


def project_danmaku(payload, cid, duration=None, *, hotspots=False, spread=False):
    """Consume a bounded XML snapshot tied to the verified first part."""
    unavailable = {"status": "unavailable", "scope": "first_part"}
    if not isinstance(payload, dict) or not cid or payload.get("cid") != cid:
        return unavailable
    if payload.get("oversize") is True:
        return {"status": "over_budget", "scope": "first_part"}
    xml = payload.get("xml")
    if not isinstance(xml, str) or len(xml.encode()) > 524288 or re.search(r"<!\s*(?:DOCTYPE|ENTITY)", xml, re.I):
        return unavailable
    try:
        root = ElementTree.fromstring(xml)
    except ElementTree.ParseError:
        return unavailable
    if root.tag != "i":
        return unavailable
    items = []
    invalid, limit = 0, 50
    timed_rows = []
    rows = root.findall("d")
    for row in rows:
        try:
            timestamp = float(row.get("p", "").split(",", 1)[0])
        except ValueError:
            invalid += 1
            continue
        if not 0 <= timestamp <= (duration if duration is not None else 1_000_000) or not row.text:
            invalid += 1
            continue
        if hotspots:
            timed_rows.append((timestamp, row.text[:200]))
        if spread or len(items) < limit:
            items.append({"time_seconds": timestamp,
                          "text": _SENSITIVE_URL.sub("[已隐藏授权链接]", row.text)[:200]})
    if spread and len(items) > 32:
        items.sort(key=lambda item: item["time_seconds"])
        items = [items[index * (len(items) - 1) // 31] for index in range(32)]
    timestamps = [item["time_seconds"] for item in items]
    return {"status": "sampled" if items else ("unavailable" if rows else "empty_snapshot"),
            "scope": "first_part", "cid": cid, "received": len(rows), "invalid": invalid, "items": items,
            "truncated": len(rows) - invalid > len(items),
            **({"hotspots": _danmaku_hotspots(timed_rows, duration),
                "hotspot_scope": "仅按可访问快照计数。排序滤除疑似重复刷屏，保留每段原始数。"} if hotspots else {}),
            "observed_sample": {"start_seconds": min(timestamps, default=None),
                                "end_seconds": max(timestamps, default=None), "count": len(timestamps)}}


def project_subtitle_track(raw, language, *, extended=False):
    """Return bounded cues and exact coverage without promoting subtitles to video coverage."""
    if not isinstance(raw, dict) or not isinstance(raw.get("body"), list) or not raw["body"]:
        return None
    cues = []
    intervals = []
    prior = -1
    text_budget = 240_000 if extended else 12_000
    cue_limit = 6000 if extended else 400
    for row in raw["body"]:
        if not isinstance(row, dict):
            return None
        start, stop, text = row.get("from"), row.get("to"), row.get("content")
        if (type(start) not in {int, float} or type(stop) not in {int, float}
                or not 0 <= start <= stop <= 1_000_000 or start < prior or not isinstance(text, str)):
            return None
        prior = start
        text = _SENSITIVE_URL.sub("[已隐藏授权链接]", text)
        if text_budget < len(text) or len(cues) >= cue_limit:
            text_budget = -1
            continue
        cues.append({"start_seconds": start, "end_seconds": stop, "text": text})
        text_budget -= len(text)
        if stop > start and text.strip():
            if intervals and start <= intervals[-1][1]:
                intervals[-1][1] = max(intervals[-1][1], stop)
            else:
                intervals.append([start, stop])
    return {"language": language, "total_lines": len(raw["body"]), "sample_lines": len(cues), "sample": cues,
            "coverage_start_seconds": intervals[0][0] if intervals else None,
            "coverage_end_seconds": intervals[-1][1] if intervals else None,
            "coverage_intervals_seconds": intervals,
            "covered_seconds": round(sum(stop - start for start, stop in intervals), 6),
            "gap_count": max(0, len(intervals) - 1),
            "truncated": len(cues) < len(raw["body"])}


def subtitle_track(cli, reference, home, language):
    if not re.fullmatch(r"[A-Za-z0-9-]{1,24}", language or ""):
        return None
    with tool_scratch("ffa-bili-subtitles-") as folder:
        result = run_whale(cli, "subtitles", reference.native_id, home, "--lan", language,
                           "--out", folder, "--print", "0")
        path = Path(folder) / f"{reference.native_id}-{language}.json"
        if result.returncode or not path.is_file():
            return None
        with path.open("rb") as stream:
            data = stream.read(2_000_001)
        if len(data) > 2_000_000:
            return None
        try:
            track = project_subtitle_track(json.loads(data), language)
            return {**track, "collected_at": evidence_collection_time()} if track else None
        except (UnicodeError, ValueError):
            return None


def bot_session_matches(cli, home, expected_uid):
    return _bot_session_failure(cli, home, expected_uid) is None


def _bot_session_failure(cli, home, expected_uid):
    if not expected_uid or not re.fullmatch(r"[1-9][0-9]{0,23}", expected_uid):
        return "tool_unavailable"
    result = run_whale(cli, "session", None, home)
    if result.returncode:
        # The fixed BiliWhale session tool uses exit 4 for every API error.
        diagnostic = result.stderr.decode("utf-8", "replace")
        code = re.search(r"(?m)^登录态无效: code=(-[0-9]+)(?=\s|$)", diagnostic)
        if result.returncode == 4 and code:
            if code[1] == "-101":
                return "bot_auth"
            if code[1] in {"-412", "-352", "-799", "-509", "-10403"}:
                return "rate_limited"
        if result.returncode == 3 and diagnostic.startswith(("缺少凭据文件:", "凭据文件里这些项是空的:")):
            return "bot_auth"
        return "read_unavailable"
    report = result.stdout.decode("utf-8", "replace")
    accounts = re.findall(r"(?m)^\s*mid[ \t]*:[ \t]*([0-9]+)[ \t]*\r?$", report)
    if len(accounts) != 1:
        return "read_unavailable"
    return None if accounts[0] == expected_uid else "bot_mismatch"


def project_comment_page(raw, reference, aid, *, page, sort):
    """Project bounded, explicitly sampled comments without exposing author identifiers."""
    key = "dynamic_id" if reference.kind == "dynamic" else "bvid"
    if (not isinstance(raw, dict) or raw.get("ok") is not True or raw.get(key) != reference.native_id
            or str(raw.get("aid")) != aid or raw.get("page") != page or raw.get("sort") != sort
            or not isinstance(raw.get("items"), list) or len(raw["items"]) > 24
            or type(raw.get("total")) is not int or raw["total"] < 0):
        return None
    items = {}
    for row in raw["items"]:
        if not isinstance(row, dict):
            return None
        reply = row.get("rpid")
        body = row.get("text")
        replies = row.get("replies")
        if (not isinstance(reply, str) or not re.fullmatch(r"[1-9][0-9]{0,31}", reply)
                or not isinstance(body, str) or type(replies) is not int or replies < 0):
            return None
        items.setdefault(reply, {
            "id": reply, "text": _SENSITIVE_URL.sub("[已隐藏授权链接]", body[:240]),
            "reply_count": replies, "pinned": row.get("tag") in ("置顶", "UP置顶"),
            **({"like_count": row["like_count"]} if type(row.get("like_count")) is int
               and 0 <= row["like_count"] < 2**53 else {}),
        })
    return {"status": "sampled" if items else "empty_page", "page": page, "sort": sort,
            "reported_total": raw["total"], "items": list(items.values())}


def read_comment_page(cli, reference, aid, home, *, page=1, sort="hot"):
    if not aid or type(page) is not int or not 1 <= page <= 3 or sort not in {"hot", "time"}:
        raise ValueError("Invalid bounded Bilibili comment request")
    result = run_whale(cli, "comments", reference.native_id, home, "--ps", "10",
                       "--pn", str(page), "--sort", sort, "--max-chars", "240", "--json")
    if result.returncode or len(result.stdout) > 64000:
        return None
    try:
        evidence = project_comment_page(json.loads(result.stdout), reference, aid, page=page, sort=sort)
        return {**evidence, "collected_at": evidence_collection_time()} if evidence else None
    except (UnicodeError, ValueError):
        return None


def verified_video_tool(reference, cli):
    context, _ = _video_tool_context(reference, cli)
    if context is None:
        return None
    tool, home, uid = context
    return (tool, home) if bot_session_matches(tool, home, uid) else None


def _video_tool_context(reference, cli):
    tool = Path(cli or "")
    home = Path(os.getenv("FFA_BILI_WHALE_PROFILE_DIR") or "")
    uid = os.getenv("FFA_BILI_BOT_UID", "")
    if (reference.kind != "video" or not reference.native_id.startswith("BV")
            or tool.name != "bili.mjs" or not tool.is_absolute() or not tool.is_file()
            or not home.is_absolute() or not re.fullmatch(r"[1-9][0-9]{0,23}", uid)):
        return None, "tool_unavailable"
    if not (home / ".bili-ai" / "credentials.json").is_file():
        return None, "bot_auth"
    return (tool, home, uid), None


def _transport_proof(evidence, document, env):
    if evidence is None:
        return None
    if "FFA_VIDEO_READER_UID" in env and document.get("transport_authentication") != "verified_bot":
        raise ValueError("Bilibili session proof unavailable")
    return {**evidence, "visibility": "public",
            "transport_authentication": "verified_bot" if "FFA_VIDEO_READER_UID" in env else "anonymous"}


async def read_public_comments(reference, tool, target, *, expanded=False):

    def read_page():
        bridge = Path(__file__).parent.parent / "external_platform" / "bili_dynamic_comments.mjs"
        with tool_scratch("ffa-bili-dynamic-comments-") as home:
            env = video_read_environment(home)
            result = _run_read_process(["node", str(bridge), str(tool.parent), reference.native_id,
                                        target["oid"], str(target["type"]), *(["20"] if expanded else [])],
                                       cwd=home, env=env)
        if result.returncode == 5:
            raise BiliTrafficPaused("Public comments restricted")
        if result.returncode or len(result.stdout) > 64000:
            return None
        document = json.loads(result.stdout)
        evidence = project_comment_page(document, reference, target["oid"], page=1, sort="hot")
        return _transport_proof(evidence, document, env)

    try:
        evidence = await _finish_blocking_read(read_page)
    except BiliTrafficPaused:
        return {"status": "blocked", "reason": "B 站当前限制公开评论读取"}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        evidence = None
    return ({**evidence, "comment_target": target, "authentication": "anonymous",
             "collected_at": evidence_collection_time()} if evidence else
            {"status": "unavailable", "reason": "无法核验当前内容的公开评论页"})


async def read_target_comments(target, aid, *, page, sort):
    reference = resolve(target)
    if reference is None or not isinstance(aid, str) or not re.fullmatch(r"[1-9][0-9]{0,23}", aid):
        raise ValueError("Invalid comment target")

    def read_page():
        context = verified_video_tool(reference, os.getenv("FFA_BILI_WHALE_CLI"))
        if context is None:
            return None
        cli, home = context
        return read_comment_page(cli, reference, aid, home, page=page, sort=sort)

    try:
        result = await _finish_blocking_read(read_page)
    except (OSError, subprocess.TimeoutExpired):
        result = None
    return {"source": asdict(reference), "metadata": {"aid": aid}, **(result or {"status": "unavailable",
            "reason": "评论页不可用或无法核验 Bot 与目标视频"})}


async def read_target_thread(target, aid, root, *, page, comment_type=1):
    reference = resolve(target)
    kinds = {1: "video", 11: "dynamic", 17: "dynamic"}
    if (reference is None or type(comment_type) is not int or kinds.get(comment_type) != reference.kind
            or (reference.kind == "video" and not reference.native_id.startswith("BV"))
            or any(not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,23}", value)
                   for value in (aid, root)) or type(page) is not int or not 1 <= page <= 3):
        raise ValueError("Invalid Bilibili thread target")

    def read_page():

        cli = Path(os.getenv("FFA_BILI_WHALE_CLI", ""))
        if not cli.is_absolute() or cli.name != "bili.mjs" or not cli.is_file():
            return None
        bridge = Path(__file__).parent.parent / "external_platform" / "bili_thread_page.mjs"
        with tool_scratch("ffa-bili-thread-") as home:
            env = video_read_environment(home)
            result = _run_read_process(["node", str(bridge), str(cli.parent), aid, reference.native_id,
                                        root, str(page), str(comment_type)], cwd=home, env=env)
        if result.returncode or len(result.stdout) > 256000:
            return None
        document = json.loads(result.stdout)
        evidence = project_thread_page(document, aid, root, page, comment_type=comment_type)
        return _transport_proof(evidence, document, env)

    try:
        result = await _finish_blocking_read(read_page)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        result = None
    if result:
        result["collected_at"] = evidence_collection_time()
    return {"source": asdict(reference), "comment_target": {"oid": aid, "type": comment_type},
            **(result or {"status": "unavailable", "reason": "无法取得与目标内容和根评论匹配的公开楼中楼证据"})}


def project_thread_page(document, aid, root, page, *, comment_type=1):
    if not isinstance(document, dict) or type(document.get("code")) is not int or document["code"] != 0:
        return None
    data = document.get("data")
    root_row = data.get("root") if isinstance(data, dict) else None
    if (not isinstance(root_row, dict) or "replies" not in data or str(root_row.get("oid")) != aid
            or str(root_row.get("rpid_str", root_row.get("rpid"))) != root
            or type(root_row.get("type")) is not int or root_row["type"] != comment_type):
        return None
    rows = data.get("replies")
    if rows is None:
        rows = []
    if not isinstance(rows, list) or len(rows) > 10:
        return None
    items = {}
    for row in rows:
        if (not isinstance(row, dict) or str(row.get("oid")) != aid
                or str(row.get("root_str", row.get("root"))) != root
                or type(row.get("type")) is not int or row["type"] != comment_type):
            return None
        reply = str(row.get("rpid_str", row.get("rpid")))
        parent = str(row.get("parent_str", row.get("parent")))
        body = row.get("content")
        body = body.get("message") if isinstance(body, dict) else None
        if not all(re.fullmatch(r"[1-9][0-9]{0,23}", i) for i in (reply, parent)) or not isinstance(body, str):
            return None
        items.setdefault(reply, {"id": reply, "parent": parent,
                                 "text": _SENSITIVE_URL.sub("[已隐藏授权链接]", body[:240])})
    return {"status": "sampled" if items else "empty_page", "page": page, "root": root,
            "authentication": "anonymous", "items": list(items.values())}


def read_whale(reference, cli, include_comments=False):
    context, error = _video_tool_context(reference, cli)
    if context is None:
        return _video_failure(error)
    cli, home, uid = context
    if error := _bot_session_failure(cli, home, uid):
        return _video_failure(error)
    result = run_whale(cli, "video", reference.native_id, home)
    if result.returncode or not result.stdout.strip():
        return _video_failure("read_unavailable")
    if len(result.stdout) > 4_000_000:
        return {"status": "unavailable", "reason": "视频结果超出读取预算"}
    try:
        document = json.loads(result.stdout)
        metadata = video_metadata(reference, document["view"], document["tags"])
        evidence = video_evidence(document["output"])
    except (TypeError, KeyError, ValueError):
        return {"status": "unavailable", "reason": "视频工具未提供有效结构化证据"}
    if evidence["status"] == "unavailable":
        return evidence
    if metadata is None:
        evidence["coverage"] += " 结构化分 P 与标签不可用。"
    else:
        if (metadata["aid"] != evidence["metadata"]["aid"]
                or metadata["first_cid"] != evidence["metadata"]["first_cid"]):
            return {"status": "unavailable", "reason": "视频工具返回的分 P 标识不一致"}
        evidence["metadata"].update(metadata)
    evidence["collected_at"] = evidence_collection_time()
    track = evidence.get("subtitles")
    if track and track["language"]:
        try:
            precise = subtitle_track(cli, reference, home, track["language"])
        except (OSError, subprocess.TimeoutExpired):
            precise = None
        if precise:
            evidence["subtitles"] = precise
            evidence["coverage"] = (
                "只统计首分 P 返回的字幕片段，时间段之间可能没有字幕。未验证其他分 P、评论或画面。"
                if precise["coverage_intervals_seconds"] else
                "首分 P 暂无可报告的字幕时段。未验证其他分 P、评论或画面。"
            )
    parts = evidence["metadata"].get("parts")
    evidence["danmaku"] = project_danmaku(document.get("danmaku"), evidence["metadata"]["first_cid"],
                                          parts[0]["duration_seconds"] if parts else None)
    if evidence["danmaku"]["status"] in {"sampled", "empty_snapshot"}:
        evidence["danmaku"]["collected_at"] = evidence["collected_at"]
    evidence["coverage"] += {
        "sampled": " 弹幕时间窗仅表示首分 P 返回样本的最早与最晚时间，不代表连续覆盖。",
        "empty_snapshot": " 本次首分 P 弹幕快照为空。",
        "over_budget": " 首分 P 弹幕快照超过读取预算。",
    }.get(evidence["danmaku"]["status"], " 首分 P 弹幕样本不可用。")
    aid = evidence.get("metadata", {}).get("aid")
    if aid and include_comments:
        try:
            comments = read_comment_page(cli, reference, aid, home)
        except (OSError, subprocess.TimeoutExpired):
            comments = None
        evidence["comments"] = comments or {"status": "unavailable"}
        evidence["coverage"] += " 热评仅尝试首屏，尚未核验后续页和楼中楼。"
    return {**evidence, "authentication": "verified_bot"}


def _run_read_process(argv, *, cwd, env, timeout=10, input_bytes=None):
    """Keep a tool and its descendants inside the lifetime of one read step."""
    if input_bytes is not None and os.name != "nt":
        raise ValueError("File-backed tool input requires the Windows launch gate")
    options = ({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt"
               else {"start_new_session": True})
    if os.name == "nt":
        from fat_fish.external_platform.windows_job import WAIT_AND_LAUNCH, WAIT_AND_LAUNCH_WITH_FILE, WindowsJob

        launch = [sys.executable, "-I", "-c", WAIT_AND_LAUNCH, *argv]
    else:
        launch = background_argv(argv)
    group = LinuxToolGroup.create()
    if group is not None:
        launch = group.command(launch)
    try:
        with ExitStack() as resources:
            if input_bytes is not None:
                # Block the shim until Job assignment, then use a regular file to avoid a pipe
                # write blocking before Windows communicate() can apply the timeout.
                directory = resources.enter_context(tempfile.TemporaryDirectory(prefix="ffa-stdin-", dir=cwd))
                source = Path(directory) / "input"
                source.write_bytes(input_bytes)
                launch = [sys.executable, "-I", "-c", WAIT_AND_LAUNCH_WITH_FILE, str(source), *argv]
            process = resources.enter_context(subprocess.Popen(
                launch, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options,
            ))
            job = None
            try:
                if os.name == "nt":
                    job = WindowsJob(process.pid)
                stdout, stderr = process.communicate(b"R" if job else None, timeout=timeout)
                return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)
            finally:
                try:
                    if job is not None:
                        job.terminate_and_wait()
                    elif os.name == "posix":
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                    elif process.poll() is None:
                        process.kill()
                    if process.poll() is None:
                        process.wait()
                except OSError as error:
                    raise ProcessCleanupUnconfirmed("BiliWhale tool teardown could not be confirmed") from error
    finally:
        if group is not None:
            try:
                group.close()
            except OSError as error:
                raise ProcessCleanupUnconfirmed("BiliWhale cgroup teardown could not be confirmed") from error



async def read_target_subtitles(target, *, part, cid, language, start_seconds=None, end_seconds=None,
                                extended=False):
    reference = resolve(target)
    if (reference is None or reference.kind != "video" or not reference.native_id.startswith("BV")
            or not re.fullmatch(r"[1-9][0-9]{0,23}", cid)
            or not re.fullmatch(r"[A-Za-z0-9-]{1,24}", language)):
        raise ValueError("Invalid subtitle request")
    window = None
    if start_seconds is not None or end_seconds is not None:
        if (language == "list" or type(start_seconds) is not int or type(end_seconds) is not int
                or not 0 <= start_seconds < end_seconds <= 1_000_000 or end_seconds - start_seconds > 300):
            raise ValueError("Invalid subtitle time window")
        window = {"start_seconds": start_seconds, "end_seconds": end_seconds}

    def read_track():
        context, error = _video_tool_context(reference, os.getenv("FFA_BILI_WHALE_CLI"))
        if context is None:
            return _video_failure(error)
        cli, home, uid = context
        bridge = Path(__file__).parent.parent / "external_platform" / "bili_subtitle_part.mjs"
        argv = ["node", str(bridge), str(cli.parent), reference.native_id, cid, language, uid]
        if window is not None:
            argv.extend((str(start_seconds), str(end_seconds)))
        result = _run_read_process(argv, cwd=cli.parent, env=whale_tool_environment(home))
        if result.returncode or len(result.stdout) > 2_100_000:
            return None
        data = json.loads(result.stdout)
        if (isinstance(data, dict) and set(data) == {"error"}
                and data["error"] in ("bot_auth", "bot_mismatch", "rate_limited")):
            return _video_failure(data["error"])
        if (not isinstance(data, dict) or data.get("bvid") != reference.native_id or data.get("cid") != cid
                or data.get("language") != language or data.get("window") != window):
            return None
        languages = data.get("available_languages")
        truncated = data.get("track_list_truncated")
        if (not isinstance(languages, list) or len(languages) > 24 or type(truncated) is not bool
                or any(not isinstance(item, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,24}", item) for item in languages)
                or len(set(languages)) != len(languages)):
            return None
        result = {"available_languages": languages, "track_list_truncated": truncated,
                  "collected_at": evidence_collection_time()}
        status = data.get("status")
        if status == "tracks_listed" and language == "list":
            return {"status": status, **result}
        if status == "track_unavailable" and language != "list":
            return {"status": status, **result}
        selected = data.get("selected_language")
        if (not isinstance(selected, str) or selected not in languages or language == "list"
                or (language != "auto" and selected != language)):
            return None
        if status == "empty_window" and window is not None and data.get("body") == []:
            return {"status": status, **result, "selected_language": selected}
        if status == "sampled" and (track := project_subtitle_track(data, selected, extended=extended)):
            if window is not None and any(
                row["from"] < start_seconds or row["to"] > end_seconds for row in data["body"]
            ):
                return None
            return {"status": "partial", **result, "selected_language": selected, "subtitles": track}
        return None

    try:
        result = await _finish_blocking_read(read_track)
    except BiliTrafficPaused:
        result = _video_failure("rate_limited")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        result = None
    return {"source": asdict(reference), "part": part, "cid": cid, "requested_language": language,
            **({"requested_window": window} if window is not None else {}),
            **(result or _video_failure("read_unavailable"))}


def whale_tool_environment(home, *, writing=False):
    # Use only the platform runtime environment and this tool's independent profile.
    try:
        _check_bili_cooldown(home)
    except BiliTrafficPaused as error:
        if not writing:
            raise
        from fat_fish.communication.model import NotSubmitted

        raise NotSubmitted("preflight") from error
    inherited = {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "LANG"}
    env = {name: value for name, value in os.environ.items() if name.upper() in inherited}
    return dict(env, USERPROFILE=str(home), HOME=str(home), DSH_HOME=str(Path(home) / "dsh"))


def _bili_public_home():
    specified = os.getenv("FFA_BILI_PUBLIC_PROFILE_DIR")
    bot_profile = os.getenv("FFA_BILI_WHALE_PROFILE_DIR")
    if specified:
        return Path(specified)
    return Path(bot_profile) / "ffa-public-read" if bot_profile else None


class BiliTrafficPaused(OSError):
    """No platform call has been dispatched under the current cooldown."""


def _check_bili_cooldown(home=None):
    from time import time

    current_bot = os.getenv("FFA_BILI_WHALE_PROFILE_DIR")
    for profile in (home, Path(current_bot) if current_bot else None, _bili_public_home()):
        if profile is None or not Path(profile).is_absolute():
            continue
        state = Path(profile) / ".bili-ai" / "traffic-state.json"
        try:
            with state.open("rb") as stream:
                payload = stream.read(2_000_001)
        except FileNotFoundError:
            continue
        except OSError as error:
            raise BiliTrafficPaused("Bilibili traffic state unavailable") from error
        try:
            if len(payload) > 2_000_000:
                raise ValueError
            value = json.loads(payload).get("until", 0)
            if type(value) not in {int, float} or not isfinite(value):
                raise ValueError
            if value > time() * 1000:
                raise BiliTrafficPaused("Bilibili traffic cooldown is active")
        except (AttributeError, OverflowError, ValueError):
            raise BiliTrafficPaused("Bilibili traffic state unavailable") from None


def whale_public_tool_environment(scratch):
    # Keep the fixed tool's traffic ledger across anonymous calls using a credential-free home.
    home = _bili_public_home() or Path(scratch)
    if not home.is_absolute() or home.is_symlink():
        raise ValueError("Anonymous tool profile must be an absolute private directory")
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    stat = home.stat()
    if os.name == "posix" and (stat.st_uid != os.geteuid() or stat.st_mode & 0o077):
        raise PermissionError("Anonymous tool profile is not private")
    state = home / ".bili-ai"
    credentials = state / "credentials.json"
    if state.is_symlink() or credentials.is_symlink() or credentials.exists():
        raise ValueError("Anonymous tool profile cannot contain Bot credentials")
    return whale_tool_environment(home)


def run_whale(cli, command, native_id, home, *options):
    scripts = {"session": "verify/session.mjs", "comments": "commands/comments.mjs",
               "subtitles": "commands/subtitles.mjs"}
    if command == "video":
        script = Path(__file__).parent.parent / "external_platform" / "bili_video_evidence.mjs"
        argv = ["node", str(script), str(cli.parent), native_id]
    else:
        script = cli.parent / scripts[command]
        argv = ["node", str(script), *([native_id] if native_id is not None else []), *options]
    return _run_read_process(argv, cwd=cli.parent, env=whale_tool_environment(home))


async def _finish_blocking_read(callback, *args):
    work = asyncio.create_task(asyncio.to_thread(callback, *args))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        result, = await asyncio.gather(work, return_exceptions=True)
        if isinstance(result, ProcessCleanupUnconfirmed):
            raise result
        raise


def project_public_video_reading(reference, metadata, payload, *, extended=False):
    """Validate the returned track separately from the summary input budget."""
    from fat_fish.memory.experience import sensitive_information

    part, = metadata["parts"]
    duration = part["duration_seconds"]
    if (not isinstance(payload, dict) or payload.get("bvid") != reference.native_id
            or payload.get("cid") != part["cid"]
            or not re.fullmatch(r"[A-Za-z0-9-]{1,24}", str(payload.get("language") or ""))):
        return {"subtitle_read": "source_unverified"}
    track = project_subtitle_track(payload, payload["language"], extended=extended)
    if track is None:
        return {"subtitle_read": "unavailable"}
    cues = track["sample"]
    end = 0
    for cue in cues:
        if (not extended and cue["start_seconds"] - end > 12) or cue["end_seconds"] > duration + 0.5:
            return {"subtitle_read": "incomplete"}
        end = max(end, cue["end_seconds"])
    text = "\n".join(cue["text"].strip() for cue in cues)
    start = track["coverage_start_seconds"]
    if (track["truncated"] or start is None
            or (not extended and (start > 3 or end < duration - 3 or len(text.encode()) > 4200 or len(cues) > 80))
            or not text.strip()
            or "[已隐藏授权链接]" in text or sensitive_information(text)
            or any(not cue["text"].strip() or cue["end_seconds"] <= cue["start_seconds"] for cue in cues)):
        return {"subtitle_read": "incomplete"}
    return {"status": "complete", "subtitle_read": "complete", "reading_mode": "public_subtitles",
            "subtitles": track, "text": text,
            "coverage": "已读完整条公开字幕轨。字幕空白时段、画面、音频及互动区尚未核验。" if extended else
                        "完成首分 P 公开字幕阅读。未核验画面、音频、评论或弹幕。"}


def video_read_environment(scratch):
    """Public visibility is independent of which session transports the request."""
    from fat_fish.external_platform.bili_read_access import read_access

    if read_access() == "anonymous":
        return whale_public_tool_environment(scratch)
    home = Path(os.environ["FFA_BILI_WHALE_PROFILE_DIR"])
    return {**whale_tool_environment(home), "FFA_VIDEO_READER_UID": os.environ["FFA_BILI_BOT_UID"]}


def _read_public_video_track(cli, reference, part, *options):
    bridge = Path(__file__).parent.parent / "external_platform" / "bili_public_video_subtitles.mjs"
    with tool_scratch("ffa-bili-public-subtitles-") as scratch:
        return _run_read_process(["node", str(bridge), str(cli.parent), reference.native_id, part["cid"], *options],
                                 cwd=scratch, env=video_read_environment(scratch))


def read_public_video_part(reference, part, *, include_incomplete=False, extended=False):
    cli = Path(os.getenv("FFA_BILI_WHALE_CLI") or "")
    if (not reference.native_id.startswith("BV") or not cli.is_absolute() or cli.name != "bili.mjs"
            or not cli.is_file() or not re.fullmatch(r"[1-9][0-9]{0,23}", part["cid"])
            or not 0 < part["duration_seconds"] <= (1_000_000 if include_incomplete or extended else MAX_PUBLIC_SUBTITLE_PART_SECONDS)):
        return {"subtitle_read": "source_unverified"}
    try:
        options = ("--extended", str(part["duration_seconds"])) if extended else ()
        result = _read_public_video_track(cli, reference, part, *options)
        if result.returncode == 4:
            return {"subtitle_read": "cooldown"}
        if extended and result.returncode in {5, 6, 7}:
            return {"subtitle_read": {5: "no_track", 6: "download_failed", 7: "over_budget"}[result.returncode]}
        if result.returncode or not 0 < len(result.stdout) <= (2_100_000 if extended else 150_000):
            return {"subtitle_read": "unavailable"}
        payload = json.loads(result.stdout)
        if isinstance(payload, dict) and payload.get("transport_authentication") == "verified_bot":
            from .bili_chat_card import redact_track

            rows = payload.get("body")
            if (not isinstance(rows, list) or len(rows) > (6000 if extended else 400)
                    or any(not isinstance(row, dict) or not isinstance(row.get("content"), str) for row in rows)
                    or not redact_track(rows)):
                return {"subtitle_read": "incomplete", "transport_authentication": "verified_bot"}
        projected = project_public_video_reading(reference, {"parts": [part]}, payload, extended=extended)
        if isinstance(payload, dict) and payload.get("transport_authentication") == "verified_bot":
            projected.update(transport_authentication="verified_bot", visibility="public")
        if include_incomplete and projected["subtitle_read"] == "incomplete":
            sampled = project_subtitle_track(payload, payload["language"], extended=extended)
            if (sampled and any(cue["text"].strip() for cue in sampled["sample"])
                    and all(cue["end_seconds"] <= part["duration_seconds"] + .5 for cue in sampled["sample"])):
                projected["subtitles"] = sampled
        if "subtitles" in projected:
            projected["subtitles"]["collected_at"] = evidence_collection_time()
        return projected
    except BiliTrafficPaused:
        return {"subtitle_read": "cooldown"}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {"subtitle_read": "unavailable"}


async def read_public_video_subtitle_part(reference, part, *, include_incomplete=False, extended=False):
    if include_incomplete or extended:
        return await _finish_blocking_read(partial(read_public_video_part, include_incomplete=include_incomplete,
                                                  extended=extended), reference, part)
    return await _finish_blocking_read(read_public_video_part, reference, part)


def _read_public_video_metadata(native_id):
    cli = Path(os.getenv("FFA_BILI_WHALE_CLI") or "")
    if not cli.is_absolute() or cli.name != "bili.mjs" or not cli.is_file():
        return None, "tool_unavailable"
    bridge = Path(__file__).parent.parent / "external_platform" / "bili_public_video_metadata.mjs"
    with tool_scratch("ffa-bili-public-video-") as scratch:
        result = _run_read_process(["node", str(bridge), str(cli.parent), native_id],
                                   cwd=scratch, env=video_read_environment(scratch))
    if result.returncode == 4:
        return None, "rate_limited"
    if result.returncode or not 0 < len(result.stdout) <= 400_000:
        return None, "read_unavailable"
    return json.loads(result.stdout), None


async def canonical_video_reference(reference):
    """Resolve an av alias only after a public response binds it to the BV."""
    if reference.kind != "video" or not reference.native_id.startswith("av"):
        return reference
    aid = int(reference.native_id[2:])
    if aid <= 0:
        return None
    try:
        document, _ = await _finish_blocking_read(_read_public_video_metadata, f"av{aid}")
    except (BiliTrafficPaused, OSError, ValueError, subprocess.TimeoutExpired):
        return None
    video = document.get("data") if isinstance(document, dict) and document.get("code") == 0 else None
    if (not isinstance(video, dict) or type(video.get("aid")) is not int or video["aid"] != aid
            or not isinstance(video.get("bvid"), str) or not re.fullmatch(r"BV[A-Za-z0-9]{10}", video["bvid"])):
        return None
    return resolve(f'https://www.bilibili.com/video/{video["bvid"]}')


def read_public_video(reference, read_subtitles=False, *, subtitle_catalog=False, play_count_only=False):
    if not reference.native_id.startswith("BV"):
        return _video_failure("tool_unavailable")
    document, error = _read_public_video_metadata(reference.native_id)
    if error:
        return {"subtitle_catalog": "blocked"} if subtitle_catalog and error == "rate_limited" else _video_failure(error)
    if play_count_only:
        data = document.get("data") if isinstance(document, dict) and document.get("code") == 0 else None
        if isinstance(data, dict) and data.get("bvid") == reference.native_id:
            views = data.get("views")
            if type(views) is int and views >= 0:
                return {"views": views}
        return _video_failure("read_unavailable")
    metadata = video_metadata(reference, document, None)
    if metadata is None:
        return {"status": "unavailable", "reason": "公开视频与请求标识不匹配"}
    video = document["data"]
    part_count = video.get("part_count")
    if type(part_count) is not int or len(metadata["parts"]) != min(part_count, 100):
        return {"status": "unavailable", "reason": "公开视频分 P 元数据不完整"}
    metadata["part_count"] = part_count
    description = video.get("desc")
    evidence = {"status": "partial", "authentication": "anonymous", "metadata": metadata,
                "collected_at": evidence_collection_time(),
                "description": _SENSITIVE_URL.sub("[已隐藏授权链接]", description[:5000])
                if isinstance(description, str) else "",
                "coverage": "仅核实公开视频元数据和简介，未读取字幕、视频画面、音频或互动区。"}
    # "authentication" is the historical public-evidence scope, not the transport.
    if document.get("transport_authentication") == "verified_bot":
        evidence.update(transport_authentication="verified_bot", visibility="public")
    if not (read_subtitles or subtitle_catalog):
        return evidence
    parts = metadata["parts"]
    total = sum(part["duration_seconds"] for part in parts)
    if (not 1 <= part_count <= MAX_PUBLIC_SUBTITLE_PARTS or not 0 < total <= MAX_PUBLIC_SUBTITLE_TOTAL_SECONDS
            or any(not 0 < part["duration_seconds"] <= MAX_PUBLIC_SUBTITLE_PART_SECONDS for part in parts)):
        return {**evidence, "subtitle_read": "over_budget"}
    if (len({part["cid"] for part in parts}) != part_count
            or (part_count == 1 and total != metadata["duration_seconds"])):
        return {**evidence, "subtitle_read": "source_unverified"}
    if subtitle_catalog:
        cli = Path(os.getenv("FFA_BILI_WHALE_CLI") or "")
        result = _read_public_video_track(cli, reference, parts[0], "--catalog")
        if result.returncode == 4:
            return {"subtitle_catalog": "blocked"}
        if result.returncode == 0 and 0 < len(result.stdout) <= 64:
            payload = json.loads(result.stdout)
            for status in ("empty", "listed"):
                if payload == {"status": status}:
                    return {"subtitle_catalog": status}
        return {"subtitle_catalog": "unavailable"}
    if part_count > 1:
        return {**evidence, "description": evidence["description"][:400], "subtitle_read": "sequential"}
    part, = metadata["parts"]
    result = {**evidence, **read_public_video_part(reference, part)}
    if result["status"] == "complete":
        result["description"] = result["description"][:400]
        document = {**result, "source": asdict(reference), "origin": "bot_exploration"}
        if len(json.dumps(document, ensure_ascii=False, allow_nan=False)) > 12_000:
            return {**evidence, "subtitle_read": "over_budget"}
    return result


async def probe_public_video_subtitles(target):
    """Check the anonymous first-part track directory without downloading a track."""
    reference = resolve(target)
    if reference is None or reference.kind != "video":
        return "unavailable"
    try:
        result = await _finish_blocking_read(lambda: read_public_video(reference, subtitle_catalog=True))
    except BiliTrafficPaused:
        return "blocked"
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return "unavailable"
    if result.get("subtitle_read") == "over_budget":
        return "over_budget"
    return result.get("subtitle_catalog", "unavailable")


async def read(reference, *, include_comments=False, owner_dynamic=False, public_only=False,
               read_subtitles=False) -> str:
    try:
        if reference.kind == "dynamic":
            from fat_fish.external_platform.bili_dynamic_detail import WhalePublicDynamicReader

            cli = Path(os.getenv("FFA_BILI_WHALE_CLI", ""))
            if not cli.is_absolute() or cli.name != "bili.mjs" or not cli.is_file():
                result = {"status": "unavailable", "reason": "B 站动态读取尚未就绪，请检查肥鱼助手的 Bilibili 设置。"}
            else:
                reader = WhalePublicDynamicReader(cli.parent)
                from fat_fish.external_platform.bili_read_access import read_access

                logged_in = await _finish_blocking_read(read_access) == "authenticated"
                if logged_in:
                    detail = await reader.read_authenticated(reference.native_id,
                                                             profile=os.environ["FFA_BILI_WHALE_PROFILE_DIR"],
                                                             account=os.environ["FFA_BILI_BOT_UID"])
                else:
                    detail = await reader.read(reference.native_id)
                result = dynamic_evidence(reference, detail)
                public_comment_target = result.get("metadata", {}).get("comment_target")
                if logged_in and result["status"] in {"complete", "partial"}:
                    item = detail["data"]["item"]
                    public = public_dynamic_access(item)
                    if not public:
                        public_comment_target = None
                        if not owner_dynamic:
                            result = {"status": "unavailable", "reason": "无法核验动态公开范围"}
                        else:
                            result.update(authentication="verified_bot", status="partial", visibility="restricted",
                                          coverage="仅限主人私聊，不可用于公开摘要或共享记忆。")
                if result["status"] == "partial" and result.get("visibility") != "restricted" and (
                        result.get("body_field") != "desc.text" or result.get("truncated")):
                    try:
                        if logged_in:
                            html = await _finish_blocking_read(_session_html, reference)
                            page = public_opus_evidence(reference, html.decode("utf-8", "strict"))
                        else:
                            page = await _finish_blocking_read(read_public_opus, reference)
                    except (OSError, ValueError, subprocess.TimeoutExpired):
                        page = None
                    if page is not None:
                        author_id = result["metadata"]["author_id"]
                        same_author = bool(author_id and author_id == page["metadata"]["author_id"])
                        if not same_author:
                            public_comment_target = None
                        if not logged_in or same_author:
                            page["metadata"]["comment_target"] = public_comment_target
                            result = page
                if result["status"] in {"partial", "complete"}:
                    result.setdefault("visibility", "public")
                    result["transport_authentication"] = "verified_bot" if logged_in else "anonymous"
                    if logged_in:
                        result["coverage"] = result["coverage"].replace("匿名详情", "登录核验详情")
                    result["collected_at"] = evidence_collection_time()
                if include_comments and result["status"] in {"partial", "complete"}:
                    result["comments"] = (await read_public_comments(reference, cli, public_comment_target)
                                          if public_comment_target else {"status": "target_unverified"})
        elif reference.kind == "video":
            if public_only:
                result = await _finish_blocking_read(read_public_video, reference, read_subtitles)
            else:
                result = await _finish_blocking_read(read_whale, reference, os.getenv("FFA_BILI_WHALE_CLI"), include_comments)
        else:
            result = await _finish_blocking_read(read_article, reference)
            if result["status"] in {"partial", "complete"}:
                result["collected_at"] = evidence_collection_time()
    except HTTPError as error:
        result = {"status": "unavailable", "reason": f"专栏 HTTP {error.code}，未继续访问"}
    except BiliTrafficPaused:
        result = _video_failure("rate_limited")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        result = (_video_failure("read_unavailable") if reference.kind == "video"
                  else {"status": "unavailable", "reason": "B 站只读请求失败或超时"})
    return json.dumps({"source": asdict(reference), **result}, ensure_ascii=False)


async def read_target(target, *, include_comments=False, owner_dynamic=False, public_only=False, read_subtitles=False):
    if os.getenv("FFA_BILI_RUNTIME_DISABLED") == "1":
        raise PermissionError("Bilibili 未启动")
    reference = resolve(target)
    if reference is None:
        raise ValueError("Unsupported Bilibili source")
    if public_only and owner_dynamic:
        raise ValueError("Public platform reads cannot use Bot credentials")
    if read_subtitles and not public_only:
        raise ValueError("Exploration subtitle reading requires a credential-free route")
    options = {"read_subtitles": True} if read_subtitles else {}
    return await read(reference, include_comments=include_comments, owner_dynamic=owner_dynamic, public_only=public_only,
                      **options)
