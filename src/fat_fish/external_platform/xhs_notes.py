"""Note targets and representations shared across the XHS content tasks."""
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

from .xhs_auth import Unavailable
from .xhs_interaction_evidence import native_id


def shared_note(text):
    urls = re.findall(r'https://[^\s<>，。；【】]+', text)
    if len(urls) != 1:
        return None
    candidate = urls[0].rstrip(").，。")
    try:
        parsed = checked_url(candidate)
    except ValueError:
        return None
    if parsed.netloc in ("xhslink.com", "www.xhslink.com"):
        return candidate if re.fullmatch(r"/(?:[\w-]+/)?[\w-]+/?", parsed.path, re.ASCII) else None
    if re.fullmatch("/(?:explore|discovery/item|search_result)/[0-9a-f]{24}/?", parsed.path):
        return candidate
    return None


@dataclass(frozen=True)
class Target:
    note: str
    token: str = ""
    source: str = "pc_feed"

    @property
    def canonical(self):
        return "https://www.xiaohongshu.com/explore/" + self.note

    @property
    def web_url(self):
        if not self.token:
            return self.canonical
        params = {"xsec_token": self.token}
        if self.source:
            params["xsec_source"] = self.source
        return self.canonical + "?" + urlencode(params)


def checked_url(url):
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc not in {
        "www.xiaohongshu.com", "xiaohongshu.com", "xhslink.com", "www.xhslink.com",
    } or "\\" in url or len(url) > 4096:
        raise ValueError("Unexpected share origin")
    return parts


def resolve(text, redirect):
    if re.fullmatch("[a-f0-9]{24}", text):
        return Target(text)
    links = re.findall(r'https://[^\s<>，。；【】]+', text)
    if len(links) != 1:
        raise ValueError("One HTTPS share link required")
    url = links[0]
    for _ in range(4):
        parts = checked_url(url)
        if parts.netloc.endswith("xhslink.com"):
            if not re.fullmatch(r"/(?:[a-zA-Z0-9_-]+/)?[a-zA-Z0-9_-]+/?", parts.path):
                raise ValueError("Invalid short link")
            url = urljoin(url, redirect(url))
            continue
        match = re.fullmatch(r"/(?:explore|discovery/item|search_result)/([0-9a-f]{24})/?", parts.path)
        if not match:
            raise ValueError("Expected note link")
        query = parse_qs(parts.query)
        return Target(match[1], query.get("xsec_token", [""])[0], query.get("xsec_source", ["pc_feed"])[0])
    raise Unavailable("分享链接跳转次数过多。")


def redirect(url):
    import httpx
    response = httpx.get(url, follow_redirects=False, timeout=10)
    if not response.is_redirect or not response.headers.get("location"):
        raise Unavailable("短链未返回可验证的笔记地址。")
    return response.headers["location"]


def verified_card(response, target):
    matches = [x for x in response["items"] if x.get("id") == target.note]
    if len(matches) != 1:
        raise Unavailable("未能唯一定位笔记。")
    card = matches[0]["note_card"]
    if card.get("note_id", target.note) != target.note:
        raise ValueError("Wrong note")
    native_id(card["user"]["user_id"])
    images = card.get("image_list", [])
    if not isinstance(images, list) or not isinstance(card.get("desc"), str):
        raise ValueError("Missing material")
    if not (card["desc"].strip() or images):
        raise Unavailable("笔记没有可核验的内容。")
    return dict(card, note_id=target.note, public_verified=False)


def public_match(card, snapshot):
    """Compare anonymous and authenticated content. Never infer visibility from a login."""
    try:
        return bool(card["desc"].strip() and snapshot.get("noteId", snapshot.get("note_id")) == card["note_id"]
                    and snapshot["user"].get("userId", snapshot["user"].get("user_id")) == card["user"]["user_id"]
                    and snapshot["title"] == card["title"] and snapshot["desc"] == card["desc"])
    except (KeyError, TypeError, AttributeError):
        return False


def anonymous(target):
    import httpx
    from xhs_cli.html_parser import extract_note_from_html

    with httpx.stream("GET", target.canonical, timeout=10, follow_redirects=False) as response:
        if response.status_code != 200:
            return {}
        content = bytearray()
        for chunk in response.iter_bytes():
            content.extend(chunk)
            if len(content) > 4_000_000:
                return {}
    return extract_note_from_html(content.decode(), target.note)


def candidates(response):
    rows = []
    for item in response.get("items", response.get("notes", [])):
        try:
            key = native_id(item.get("id", item.get("note_id")))
            card = item.get("note_card", item)
            title = str(card.get("display_title") or card.get("title") or "无标题")[:120]
            rows.append((Target(key, item.get("xsec_token") or "", item.get("xsec_source") or "pc_feed"), title))
        except (ValueError, TypeError, AttributeError):
            continue
    return rows
