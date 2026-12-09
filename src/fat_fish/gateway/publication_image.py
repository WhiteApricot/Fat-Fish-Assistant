"""Normalize ordered native image components for a version-bound Bilibili draft."""

import asyncio
import base64
import binascii
from collections import OrderedDict
from dataclasses import dataclass
import re
from time import monotonic
from urllib.parse import urlsplit

from fat_fish.external_platform.image_publication import (
    MAX_PUBLICATION_IMAGES, pack_images, prepare_publication_image,
)
from fat_fish.integrations.text_files import fetch_bytes
from fat_fish.memory.experience import sensitive_information

_INPUT_LIMIT = 3 * 1024 * 1024
_QQ_CDN_DOMAINS = ("qpic.cn", "gtimg.cn", "multimedia.nt.qq.com.cn")


def _qq_image_url(value):
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        return (parsed.scheme == "https" and parsed.port in (None, 443) and parsed.username is None
                and not parsed.fragment
                and any(host == domain or host.endswith("." + domain) for domain in _QQ_CDN_DOMAINS))
    except ValueError:
        return False


def native_publication_images(event):
    return tuple(getattr(part, "url", None) or getattr(part, "file", None)
                 for part in event.get_messages() if type(part).__name__ == "Image")


@dataclass(frozen=True)
class ImageObservation:
    expires: float
    turn: str
    inputs: tuple
    text: str


class RecentPublicationImages:
    def __init__(self, *, clock=monotonic):
        self.clock = clock
        self.rooms = OrderedDict()
        self.observations = OrderedDict()
        self.drafts = OrderedDict()

    def remember(self, scope, event, references, inputs=()):
        if (not 1 <= len(references) <= MAX_PUBLICATION_IMAGES
                or any(not isinstance(ref, str) or not _qq_image_url(ref) for ref in references)):
            return
        now = self.clock()
        visible = [row for row in self.rooms.get(scope, ()) if row[0] > now]
        if any(row[1] == event for row in visible):
            return
        self.rooms[scope] = (*visible[-2:], (now + 900, event, references, tuple(inputs)))
        self.rooms.move_to_end(scope)
        if len(self.rooms) > 8:
            self.rooms.popitem(last=False)

    def resolve(self, scope, count):
        now = self.clock()
        batches = [refs for expires, _, refs, _ in self.rooms.get(scope, ()) if expires > now]
        if not batches:
            return ()
        if count is None:
            return batches[-1]
        images = tuple(image for refs in batches for image in refs)
        return images[-count:] if 1 <= count <= MAX_PUBLICATION_IMAGES and len(images) >= count else ()

    def source_inputs(self, scope, references):
        now = self.clock()
        return tuple(item for expires, _, refs, inputs in self.rooms.get(scope, ())
                     if expires > now and set(refs).intersection(references) for item in inputs)

    def observe_delivery(self, scope, references, turn, inputs, text):
        now = self.clock()
        if not inputs or not any(event == turn and expires > now and refs == references
                                 for expires, event, refs, _ in self.rooms.get(scope, ())):
            return
        text = " ".join(text.split())
        if (len(text) < 6 or sensitive_information(text) or re.search(r"<[/!]?\w|【系统】|://", text)
                or re.search(r"没(?:能)?看(?:到|见)(?:这|您|你|图片|图)|无法看图|看不到(?:图片|图)|没有收到(?:图片|图)", text)):
            return
        key = (scope, references)
        previous = self.observations.get(key)
        if previous and previous.turn == turn and self.current(previous):
            text = previous.text + "\n" + text
        self.observations[key] = ImageObservation(now + 300, turn, tuple(inputs), text[:900])
        self.observations.move_to_end(key)
        if len(self.observations) > 24:
            self.observations.popitem(last=False)

    def current(self, observation):
        return self.clock() < observation.expires

    def observation(self, scope, references):
        result = self.observations.get((scope, references))
        return result if result and self.current(result) else None

    def bind_draft(self, scope, version, references):
        key = (scope, version)
        self.drafts[key] = (self.clock() + 900, references)
        self.drafts.move_to_end(key)
        if len(self.drafts) > 24:
            self.drafts.popitem(last=False)

    def draft_references(self, scope, version):
        item = self.drafts.get((scope, version))
        return item[1] if item and item[0] > self.clock() else ()


async def publication_image(event, platform, allowed):
    return await publication_images(native_publication_images(event), platform, allowed)


async def publication_images(references, platform, allowed):
    if not 1 <= len(references) <= MAX_PUBLICATION_IMAGES:
        raise ValueError("Invalid native image count")
    images = []
    for reference in references:
        if not await asyncio.to_thread(allowed):
            raise PermissionError("Publication image authorization changed")
        images.append(await _read_image(reference, platform, allowed))
    return pack_images(images)


async def _read_image(reference, platform, allowed):
    if not isinstance(reference, str):
        raise ValueError("Native image unavailable")
    if reference.startswith("base64://"):
        encoded = reference.removeprefix("base64://")
        if len(encoded) > (_INPUT_LIMIT + 2) // 3 * 4:
            raise ValueError("Image exceeds input budget")
        try:
            raw = base64.b64decode(encoded, validate=True)
        except binascii.Error as error:
            raise ValueError("Invalid native image") from error
    elif platform == "qq":
        import aiohttp

        try:
            raw = await fetch_bytes(reference, _INPUT_LIMIT, allow_url=_qq_image_url)
        except aiohttp.ClientError as error:
            raise ValueError("Native QQ image unavailable") from error
    else:
        raise ValueError("Image unavailable on the current native route")
    if not await asyncio.to_thread(allowed):
        raise PermissionError("Publication image authorization changed")
    return await asyncio.to_thread(prepare_publication_image, raw)
