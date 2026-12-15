"""Native SnowLuma private-file actions and bounded download staging."""
import asyncio
import hashlib
import ipaddress
import math
import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from uuid import uuid4

import aiohttp
from aiohttp.resolver import DefaultResolver
from yarl import URL

from fat_fish.adapters.onebot_retraction import qq_id, signed_id
from fat_fish.communication.model import ChatKind, NativeReplyReceipt, NotSubmitted
from fat_fish.work.protocol import ARTIFACT_LIMIT

QQ_FILE_DOMAINS = ("qq.com", "qpic.cn", "tenpay.com", "weiyun.com")
PRIVATE_FILE_HTTP_PORTS = {80, 443, 8080}


def _public_address(value):
    ip = ipaddress.ip_address(value)
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def _qq_host(host):
    return any(host == root or host.endswith("." + root) for root in QQ_FILE_DOMAINS)


class PublicResolver(DefaultResolver):
    async def resolve(self, host, port=0, family=0):
        records = await super().resolve(host, port, family=family)
        if not records or any(not _public_address(row["host"]) for row in records):
            raise OSError("Private address in native file download")
        return records


def qq_https(url):
    if not isinstance(url, str) or len(url) > 4096:
        raise NotSubmitted("Invalid native file URL")
    try:
        target = URL(url)
        host = target.host or ""
        if (target.scheme != "https" or target.port != 443 or target.user is not None
                or target.fragment or not _qq_host(host)):
            raise NotSubmitted("Unverified native file URL")
    except ValueError:
        raise NotSubmitted("Invalid native file URL") from None
    return target


def native_private_file_endpoint(response):
    """Validate only the URL returned by the pinned SnowLuma native download action."""
    url = response.get("url") if isinstance(response, dict) else None
    if not isinstance(url, str) or not 0 < len(url) <= 4096:
        raise NotSubmitted("Invalid native private-file response")
    if not url.startswith("http://"):
        return qq_https(url)
    try:
        if not re.fullmatch(r"[!-~]+", url) or "\\" in url:
            raise ValueError("Invalid URL characters")
        target = URL(url, encoded=True)
        host = target.host or ""
        if not _qq_host(host) and not _public_address(host):
            raise ValueError("Invalid public download host")
        if (target.explicit_port not in PRIVATE_FILE_HTTP_PORTS or target.user is not None or target.password is not None
                or target.fragment or target.path == "/" or target.path.startswith("//")
                or any(segment in {".", ".."} for segment in target.path.split("/"))
                or not target.raw_query_string.endswith("&isthumb=0")
                or list(target.query.getall("isthumb", [])) != ["0"]):
            raise ValueError("Invalid native private-file route")
    except ValueError:
        raise NotSubmitted("Unverified native private-file URL") from None
    return target


def file_name(value):
    if (not isinstance(value, str) or not 0 < len(value) <= 180 or value in {".", ".."}
            or value.endswith((".", " ")) or any(x in value for x in '\\/:<>|?*"\x00\r\n')):
        raise NotSubmitted("Invalid file name")
    return value


def private_attachment(event, message):
    if message.conversation.kind is not ChatKind.PRIVATE or message.sender.subject != message.conversation.peer:
        raise NotSubmitted("Unverified native file origin")
    originals = getattr(event.message_obj, "raw_message", None)
    segments = originals.get("message") if isinstance(originals, dict) else None
    data = [p.get("data") for p in (segments or []) if isinstance(p, dict) and p.get("type") == "file"]
    if len(data) != 1 or not isinstance(data[0], dict):
        raise NotSubmitted("Expected a single attached native file")
    item = data[0]
    file_id = item.get("file_id")
    if not isinstance(file_id, str) or not 0 < len(file_id) <= 2048 or any(c in file_id for c in "\r\n\x00"):
        raise NotSubmitted("Invalid private file ID")
    digest = item.get("file_hash")
    filename = item.get("file_name") or item.get("name")
    if not filename:
        media = [m.filename for m in message.media if m.kind == "file" and m.filename]
        filename = media[0] if len(media) == 1 else None
    return file_id, digest if isinstance(digest, str) and len(digest) < 256 else "", file_name(filename)


def native_private_parts(event, message):
    room, sender = message.conversation, message.sender.subject
    raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
    if (room.provider.platform != "qq" or room.kind is not ChatKind.PRIVATE or sender != room.peer
            or sender == room.bot or not isinstance(raw, dict)
            or raw.get("post_type") != "message" or raw.get("message_type") != "private"
            or qq_id(raw.get("self_id")) != room.bot or qq_id(raw.get("user_id")) != sender
            or signed_id(raw.get("message_id")) != message.message_id
            or ("target_id" in raw and qq_id(raw["target_id"]) != room.bot)
            or not isinstance(raw.get("message"), list)):
        raise NotSubmitted("Unverified QQ private-file event")
    return raw


def standalone_private_file(event, message):
    try:
        raw = native_private_parts(event, message)
        parts = raw["message"]
        if any(not isinstance(part, dict)
               or (part.get("type") != "file"
                   and not (part.get("type") == "text" and isinstance(part.get("data"), dict)
                            and isinstance(part["data"].get("text"), str) and not part["data"]["text"].strip()))
               for part in parts):
            return None
        return private_attachment(event, message)[2]
    except NotSubmitted:
        return None


def native_work_file_command(raw):
    """Return a provisional attachment reply hold from the native private command."""
    if (not isinstance(raw, dict) or raw.get("post_type") != "message"
            or raw.get("message_type") != "private" or not isinstance(raw.get("message"), list)):
        return None
    sender, bot = qq_id(raw.get("user_id")), qq_id(raw.get("self_id"))
    if sender is None or bot is None or sender == bot:
        return None
    text, replies = [], []
    for part in raw["message"]:
        if not isinstance(part, dict) or not isinstance(data := part.get("data"), dict):
            return None
        kind = part.get("type")
        if kind == "text" and isinstance(data.get("text"), str):
            text.append(data["text"])
        elif kind == "reply" and (ident := signed_id(data.get("id"))) is not None:
            replies.append(ident)
        elif kind != "at" or qq_id(data.get("qq")) not in {sender, bot}:
            return None
    words = "".join(text).strip().split()
    if (len(words) not in {3, 4} or words[0].lower() != "/work" or words[1] not in {"save", "overwrite"}
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", words[2])):
        return None
    if len(words) == 3 and len(replies) == 1:
        return words[1], words[2], False, replies[0]
    if len(words) == 4 and words[3] == "recent" and not replies:
        return words[1], words[2], True, None
    return None


@dataclass(frozen=True)
class PrivateFile:
    message_id: str
    metadata: tuple[str, str, str]
    received_at: float
    size: int | None = None
    md5: str | None = None
    ingress_at: float | None = None


def _ingress_at(event):
    get_extra = getattr(event, "get_extra", None)
    stamp = get_extra("_ffa_ingress_monotonic") if get_extra is not None else None
    return stamp if type(stamp) in {int, float} and math.isfinite(stamp) else None


def _preceded_command(item, raw_command, command_ingress):
    if item.ingress_at is not None and command_ingress is not None:
        return item.ingress_at <= command_ingress
    command_time = raw_command.get("time")
    return type(command_time) in {int, float} and item.received_at <= command_time


def _file_integrity(raw):
    item = next(part["data"] for part in raw["message"]
                if isinstance(part, dict) and part.get("type") == "file")
    size = item.get("file_size", item.get("size"))
    if isinstance(size, str) and re.fullmatch(r"[0-9]{1,12}", size):
        size = int(size)
    md5 = item.get("md5")
    return (size if type(size) is int and size >= 0 else None,
            md5.lower() if isinstance(md5, str) and re.fullmatch(r"[0-9a-fA-F]{32}", md5) else None)


class PrivateFiles:
    """Bounded native private-file evidence from admitted live OneBot ingress."""

    def __init__(self, clock=time.time):
        self.clock = clock
        self.lock = Lock()
        self.records = OrderedDict()

    @staticmethod
    def scope(message):
        return message.conversation.storage_key, message.sender.storage_key

    def capture(self, event, message):
        try:
            raw = native_private_parts(event, message)
            received_at = raw.get("time")
            if type(received_at) not in {int, float} or not -10 <= self.clock() - received_at <= 300:
                return
            metadata = private_attachment(event, message)
        except NotSubmitted:
            return
        item = PrivateFile(message.message_id, metadata, received_at, *_file_integrity(raw),
                           ingress_at=_ingress_at(event))
        key = (*self.scope(message), item.message_id)
        with self.lock:
            self.records[key] = item
            self.records.move_to_end(key)
            while len(self.records) > 128:
                self.records.popitem(last=False)

    def select(self, event, message, *, recent=False, recalled, expected=None):
        raw = native_private_parts(event, message)
        command_ingress = _ingress_at(event)
        parts = [part for part in raw["message"] if isinstance(part, dict)]
        if any(part.get("type") == "file" for part in parts):
            if recent or message.reply_to:
                raise NotSubmitted("Use one native file attachment source")
            if recalled(message.message_id):
                raise NotSubmitted("QQ file was recalled")
            metadata = private_attachment(event, message)
            return PrivateFile(message.message_id, metadata, self.clock(), *_file_integrity(raw))
        replies = [part.get("data") for part in parts if part.get("type") == "reply"]
        if replies or message.reply_to:
            quote_id = signed_id(replies[0].get("id")) if len(replies) == 1 and isinstance(replies[0], dict) else None
            if (recent or quote_id is None or quote_id != message.reply_to
                    or message.quoted_sender not in {None, message.sender.subject}):
                raise NotSubmitted("Unverified QQ file reply")
            key = (*self.scope(message), quote_id)
            with self.lock:
                selected = self.records.get(key)
            if (selected is not None and (expected is None or selected == expected)
                    and -10 <= self.clock() - selected.received_at <= 300
                    and _preceded_command(selected, raw, command_ingress)
                    and not recalled(quote_id)):
                return selected
            raise NotSubmitted("Quoted QQ file was not observed in this chat")
        if recent:
            scope = self.scope(message)
            with self.lock:
                candidates = [item for key, item in self.records.items()
                              if key[:2] == scope and -10 <= self.clock() - item.received_at <= 90
                              and _preceded_command(item, raw, command_ingress)]
            candidates = [item for item in candidates if not recalled(item.message_id)]
            if expected is not None:
                candidates = [item for item in candidates if item == expected]
            if len(candidates) == 1:
                return candidates[0]
        raise NotSubmitted("Expected one verified QQ attachment")


async def receive_private_file(provider, event, message, directory, allowed, *, recent=False):
    client = provider.context.platform_instance()
    if client is None or qq_id(message.sender.subject) is None or not allowed():
        raise NotSubmitted("File download not authorized")
    def recalled(message_id):
        return provider.retractions is not None and provider.retractions.is_recalled(
            message.conversation, message.sender.subject, message_id)

    get_extra = getattr(event, "get_extra", None)
    expected = get_extra("_ffa_work_attachment") if get_extra is not None else None
    selected = provider.private_files.select(event, message, recent=recent, recalled=recalled, expected=expected)
    ident, digest, filename = selected.metadata
    if not allowed() or recalled(selected.message_id):
        raise NotSubmitted("File download authorization revoked")
    response = await asyncio.wait_for(client.get_client().call_action(
        "get_private_file_url", user_id=int(message.sender.subject), file_id=ident, file_hash=digest,
    ), timeout=12)
    url = native_private_file_endpoint(response)
    if not allowed() or recalled(selected.message_id):
        raise NotSubmitted("File download authorization revoked")
    if selected.size is not None and selected.size > ARTIFACT_LIMIT:
        raise NotSubmitted("File download exceeds limit")
    transfer = str(uuid4())
    output = directory / transfer
    connector = aiohttp.TCPConnector(resolver=PublicResolver(), use_dns_cache=False)
    limit = aiohttp.ClientTimeout(total=120, sock_read=20)
    count = 0
    sha = hashlib.sha256()
    md5 = hashlib.md5(usedforsecurity=False) if selected.md5 is not None else None
    try:
        async with aiohttp.ClientSession(connector=connector, timeout=limit, trust_env=False,
                                         auto_decompress=False, cookie_jar=aiohttp.DummyCookieJar()) as session:
            async with session.get(url, allow_redirects=False, headers={"Accept-Encoding": "identity"}) as remote:
                if (remote.status != 200 or remote.headers.get("Content-Encoding", "identity") != "identity"
                        or remote.content_length is not None
                        and remote.content_length > ARTIFACT_LIMIT):
                    raise NotSubmitted("File download failed or exceeds limit")
                with output.open("xb") as stream:
                    async for chunk in remote.content.iter_chunked(262144):
                        count += len(chunk)
                        if count > ARTIFACT_LIMIT or not allowed() or recalled(selected.message_id):
                            raise NotSubmitted("File download limit exceeded or authorization revoked")
                        stream.write(chunk)
                        sha.update(chunk)
                        if md5 is not None:
                            md5.update(chunk)
                if remote.content_length is not None and count != remote.content_length:
                    raise NotSubmitted("Incomplete native file")
                if ((selected.size is not None and count != selected.size)
                        or (md5 is not None and md5.hexdigest() != selected.md5)):
                    raise NotSubmitted("Native file metadata did not match the download")
                if not allowed() or recalled(selected.message_id):
                    raise NotSubmitted("File download authorization revoked")
    except (OSError, aiohttp.ClientError, asyncio.TimeoutError):
        output.unlink(missing_ok=True)
        raise NotSubmitted("QQ file download failed or could not be authorized") from None
    except BaseException:
        output.unlink(missing_ok=True)
        raise
    return {"artifact_id": transfer, "filename": filename, "sha256": sha.hexdigest(),
            "size": count, "content_type": "application/octet-stream", "path": str(output)}


async def upload_private_file(provider, target, message, allowed):
    if (target.kind is not ChatKind.PRIVATE or provider.outbound_origin(target) is None
            or qq_id(target.peer) is None or not await provider.healthy() or len(message.media) != 1
            or message.mentions or message.media[0].kind != "file"):
        raise NotSubmitted("Invalid OneBot private file route")
    item = message.media[0]
    if not item.reference or not Path(item.reference).is_absolute():
        raise NotSubmitted("Expected a staged local file")
    path = Path(item.reference)
    filename = file_name(item.filename)
    adapter = provider.context.platform_instance()
    if adapter is None or not path.is_file() or not allowed():
        raise NotSubmitted("Private file submission revoked")
    # SnowLuma uploads and sends this segment once. upload_private_file only returns a file ID.
    receipt = await asyncio.wait_for(adapter.get_client().call_action(
        "send_private_msg", user_id=int(target.peer),
        message=[{"type": "file", "data": {"file": path.as_uri(), "name": filename}}],
    ), timeout=120)
    ident = signed_id(receipt.get("message_id")) if isinstance(receipt, dict) else None
    if ident is None:
        raise ConnectionError("OneBot file acceptance unconfirmed")
    return NativeReplyReceipt(ident, True)
