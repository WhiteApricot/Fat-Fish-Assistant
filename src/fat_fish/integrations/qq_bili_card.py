"""Extract one public Bilibili source from a structured OneBot share card."""
import json
import re
from collections import OrderedDict
from dataclasses import dataclass
from time import monotonic
from typing import Callable
from urllib.parse import parse_qs, urlsplit

from fat_fish.integrations.bilibili_read import resolve

_SHORT = re.compile(r"/[A-Za-z0-9]{2,32}/?")
_BV = re.compile(r"BV[0-9A-Za-z]{10}")
_FOLLOWUP = re.compile(
    r"(?:(?:请|求|帮我|再|继续)\s*)*"
    r"(?:(?:说说|讲讲|解释(?:一下)?|分析(?:一下)?|解析(?:一下)?|拆解(?:一下)?|解读(?:一下)?)\s*)?"
    r"(?:(?:这个|这条|这段|刚才的|刚看过的)(?:视频|片段)?\s*(?:的)?)?"
    r"(?:笑点(?:解析|在哪(?:儿|里)?|是什么)?|梗(?:解析|是什么|在哪(?:儿|里)?)?|"
    r"看点(?:是什么|在哪(?:儿|里)?)?|为什么(?:好笑|搞笑)|哪里好笑)(?:啊|呢|吗|呀)?",
)


def is_card_followup(question, focus=()):
    from fat_fish.integrations.bili_chat_video import video_evidence_followup

    return ((len(question) <= 48 and _FOLLOWUP.fullmatch(question) is not None)
            or video_evidence_followup(question, focus))


@dataclass(frozen=True)
class CardRead:
    url: str
    inputs: tuple
    expires: float
    source_allowed: Callable[[], bool] | None = None
    retry_scope: tuple | None = None
    comments: tuple = ()


class RecentCardReads:
    """Retain the last delivered video answer or retry target within one private scope."""

    def __init__(self, *, clock=monotonic):
        self.clock = clock
        self.entries = OrderedDict()

    def begin(self, scope):
        previous = self.entries.pop(scope, (None, None))[1]
        turn = object()
        self.entries[scope] = (turn, None)
        if len(self.entries) > 128:
            self.entries.popitem(last=False)
        return turn, previous if previous and self.current(previous) else None

    def current(self, read):
        return self.clock() < read.expires and (read.source_allowed is None or read.source_allowed())

    def remember(self, scope, turn, url, inputs, previous=None, *, source_allowed=None, retry_scope=None, comments=()):
        reference = resolve(url)
        if (self.entries.get(scope, (None,))[0] is not turn or reference is None
                or reference.kind != ("dynamic" if comments else "video") or not inputs):
            return
        if previous:
            if reference.url != previous.url or not self.current(previous):
                return
            if previous.retry_scope is not None and retry_scope is None:
                read = CardRead(reference.url, previous.inputs, min(previous.expires, self.clock() + 120),
                                previous.source_allowed)
            elif previous.retry_scope is None and retry_scope is not None:
                read = CardRead(reference.url, previous.inputs + tuple(inputs), self.clock() + 900,
                                previous.source_allowed, retry_scope)
            else:
                read = previous
        else:
            lifetime = 900 if retry_scope is not None else 120
            read = CardRead(reference.url, tuple(inputs), self.clock() + lifetime, source_allowed, retry_scope, comments)
        self.entries[scope] = (turn, read)


def _public_url(value):
    if not isinstance(value, str) or len(value) > 2048:
        return None
    from fat_fish.integrations.bili_shortlink import canonical_shortlink

    if short := canonical_shortlink(value):
        return short
    try:
        url = urlsplit(value)
        if url.scheme not in {"http", "https"} or url.username or url.password or url.port:
            return None
        if url.scheme == "http" and url.hostname == "b23.tv" and _SHORT.fullmatch(url.path):
            return "https://b23.tv" + url.path.rstrip("/")
    except ValueError:
        return None
    ref = resolve(value)
    return ref.url if ref else None


def card_link(raw):
    if not isinstance(raw, dict) or not isinstance(raw.get("message"), list):
        return None
    links = set()
    for part in raw["message"][:24]:
        if not isinstance(part, dict) or part.get("type") not in {"json", "ark", "share"}:
            continue
        data = part.get("data")
        if not isinstance(data, dict):
            continue
        if part["type"] == "share":
            if found := _public_url(data.get("url")):
                links.add(found)
            continue
        payload = data.get("data") or data.get("json")
        if isinstance(payload, str) and len(payload) <= 16384:
            try:
                payload = json.loads(payload)
            except (ValueError, RecursionError):
                continue
        if not isinstance(payload, dict) or not isinstance(payload.get("meta"), dict):
            continue
        for meta in payload["meta"].values():
            if not isinstance(meta, dict):
                continue
            for field in ("qqdocurl", "jumpUrl", "jump_url", "shareUrl", "share_url", "url", "webUrl"):
                if found := _public_url(meta.get(field)):
                    links.add(found)
                    break
            else:
                brand = " ".join(str(meta.get(key, ""))[:120] for key in ("title", "source", "appName"))
                if not re.search(r"哔哩哔哩|bilibili|^B站$", brand.strip(), re.I):
                    continue
                page = meta.get("pagePath") or meta.get("pagepath") or meta.get("path") or ""
                if not isinstance(page, str) or len(page) > 1024:
                    continue
                try:
                    params = parse_qs(urlsplit(page).query, max_num_fields=30)
                except ValueError:
                    continue
                for key in ("bvid", "bvId", "bv_id"):
                    values = params.get(key, [])
                    if len(values) == 1 and _BV.fullmatch(values[0]):
                        links.add("https://www.bilibili.com/video/" + values[0])
                for key in ("aid", "avid"):
                    values = params.get(key, [])
                    if not links and len(values) == 1 and re.fullmatch(r"[1-9][0-9]{0,18}", values[0]):
                        links.add("https://www.bilibili.com/video/av" + values[0])
    return next(iter(links)) if len(links) == 1 else None



def native_card_link(part):
    """Read only supported native components, never arbitrary card text."""
    kind = type(part).__name__
    if kind == "Share":
        return _public_url(getattr(part, "url", None))
    if kind == "Json":
        return card_link({"message": [{"type": "json", "data": {"data": getattr(part, "data", None)}}]})
    return None


def normalize_cards(event):
    parts = event.get_messages()
    candidates = [(part, native_card_link(part)) for part in parts]
    sources = {link for _, link in candidates if link}
    raw = card_link(getattr(event.message_obj, "raw_message", None))
    if raw:
        sources.add(raw)
    if len(sources) != 1:
        return event.message_str
    url, = sources
    from astrbot.api.message_components import Plain

    # Replace only the matching card. Other unsupported content still reaches the media gate.
    if any(link == url for _, link in candidates):
        parts[:] = [Plain(url) if link == url else part for part, link in candidates]
    text = event.message_str or ""
    if url not in text:
        text = "\n".join(filter(None, (text.strip(), url)))
    event.message_str = event.message_obj.message_str = text
    event.set_extra("_ffa_qq_bili_card_link", url)
    return text
