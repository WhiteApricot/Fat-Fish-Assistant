"""Extract a single Xiaohongshu note from supported OneBot card fields."""
import json
import re
from urllib.parse import parse_qs, urlencode, urlsplit

from fat_fish.external_platform.xhs_notes import shared_note

URL_FIELDS = ("qqdocurl", "jumpUrl", "jump_url", "shareUrl", "share_url", "url", "webUrl")
NOTE_ID = re.compile("[0-9a-f]{24}")


def note_url(value):
    if not isinstance(value, str) or not 0 < len(value) <= 2048 or any(c.isspace() for c in value):
        return None
    if value.startswith("http://"):
        value = "https://" + value[7:]
    return value if shared_note(value) == value else None


def miniapp_links(meta):
    links = {url for key in URL_FIELDS if (url := note_url(meta.get(key)))}
    if links:
        return links
    brand = " ".join(str(meta.get(key, ""))[:120] for key in ("title", "source", "appName", "app_name", "tag"))
    if not re.search(r"小红书|xiaohongshu", brand, re.I):
        return set()
    page = meta.get("pagePath") or meta.get("pagepath") or meta.get("path")
    if not isinstance(page, str) or len(page) > 2048 or not page.lstrip("/").startswith("pages/"):
        return set()
    try:
        parsed = urlsplit(page)
        if parsed.scheme or parsed.netloc:
            return set()
        params = parse_qs(parsed.query, max_num_fields=30)
    except ValueError:
        return set()
    embedded = {url for key in ("url", "shareUrl", "jumpUrl") for value in params.get(key, [])
                if (url := note_url(value))}
    if embedded:
        return embedded
    ids = {value for key in ("noteId", "note_id") for value in params.get(key, []) if NOTE_ID.fullmatch(value)}
    if len(ids) != 1:
        return set()
    (ident,) = ids
    auth = {key: params[key][0] for key in ("xsec_token", "xsec_source")
            if key in params and len(params[key]) == 1 and len(params[key][0]) <= 512}
    return {"https://www.xiaohongshu.com/explore/" + ident + ("?" + urlencode(auth) if auth else "")}


def card_links(parts):
    links = set()
    for part in parts[:24]:
        kind = part.get("type") if isinstance(part, dict) else None
        data = part.get("data") if kind in ("json", "ark", "share") else None
        if not isinstance(data, dict):
            continue
        if kind == "share":
            if url := note_url(data.get("url")):
                links.add(url)
            continue
        payload = data.get("data") or data.get("json")
        if isinstance(payload, str) and len(payload) <= 16384:
            try:
                payload = json.loads(payload)
            except (ValueError, RecursionError):
                continue
        meta = payload.get("meta") if isinstance(payload, dict) else None
        if isinstance(meta, dict):
            for item in list(meta.values())[:16]:
                if isinstance(item, dict):
                    links.update(miniapp_links(item))
    return links


def native_links(part):
    kind = type(part).__name__
    if kind == "Share":
        return card_links([{"type": "share", "data": {"url": getattr(part, "url", None)}}])
    if kind == "Json":
        return card_links([{"type": "json", "data": {"data": getattr(part, "data", None)}}])
    return set()


def normalize_xhs_card(event):
    parts = event.get_messages()
    candidates = [(part, native_links(part)) for part in parts[:24]]
    raw = getattr(event.message_obj, "raw_message", None)
    raw = raw.get("message") if isinstance(raw, dict) else None
    links = card_links(raw) if isinstance(raw, list) else set()
    links.update(url for _, urls in candidates for url in urls)
    if len(links) != 1:
        return None
    (url,) = links
    from astrbot.api.message_components import Plain
    if any(found for _, found in candidates):
        parts[:len(candidates)] = [Plain(url) if found else part for part, found in candidates]
    text = event.message_str or ""
    if url not in text:
        text = "\n".join(filter(None, (text.strip(), url)))
    event.message_str = event.message_obj.message_str = text
    event.set_extra("_ffa_qq_xhs_card_link", url)
    return text


async def quoted_xhs_link(event, reply_to=None):
    """Extract a unique Xiaohongshu note link from a quoted QQ message (Reply chain or get_msg)."""
    links = set()
    get_msgs = getattr(event, "get_messages", None)
    parts = get_msgs() if callable(get_msgs) else ()
    for part in parts[:24]:
        if type(part).__name__ != "Reply":
            continue
        chain = getattr(part, "chain", None) or ()
        for item in chain[:24]:
            links.update(native_links(item))
            item_text = getattr(item, "text", None)
            if isinstance(item_text, str):
                found = shared_note(item_text)
                if found:
                    links.add(found)
        msg_str = getattr(part, "message_str", None)
        if isinstance(msg_str, str):
            found = shared_note(msg_str)
            if found:
                links.add(found)
    if len(links) == 1:
        return next(iter(links))
    if not reply_to:
        return None
    bot = getattr(event, "bot", None)
    api = getattr(bot, "api", None)
    call_action = getattr(api, "call_action", None)
    if not callable(call_action):
        return None
    try:
        mid = int(reply_to)
        data = await call_action("get_msg", message_id=mid)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    payload = data.get("data") if isinstance(data.get("data"), dict) else data
    raw_segments = payload.get("message")
    if isinstance(raw_segments, list):
        links.update(card_links(raw_segments))
        for seg in raw_segments[:24]:
            if isinstance(seg, dict) and seg.get("type") == "text":
                txt = (seg.get("data") or {}).get("text")
                if isinstance(txt, str):
                    found = shared_note(txt)
                    if found:
                        links.add(found)
    raw_msg = payload.get("raw_message")
    if isinstance(raw_msg, str):
        found = shared_note(raw_msg)
        if found:
            links.add(found)
    return next(iter(links)) if len(links) == 1 else None
