"""Extract one public Bilibili source from a structured OneBot share card."""
import json
import re
from urllib.parse import parse_qs, urlsplit

from fat_fish.integrations.bilibili_read import resolve

_SHORT = re.compile(r"/[A-Za-z0-9]{2,32}/?")
_BV = re.compile(r"BV[0-9A-Za-z]{10}")


def _public_url(value):
    if not isinstance(value, str) or len(value) > 2048:
        return None
    try:
        url = urlsplit(value)
        if url.scheme not in {"http", "https"} or url.username or url.password or url.port:
            return None
        if url.hostname == "b23.tv" and _SHORT.fullmatch(url.path):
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
