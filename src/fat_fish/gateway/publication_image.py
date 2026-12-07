"""Normalize one actual image component for a version-bound Bilibili draft."""

import asyncio
import base64
import binascii
from io import BytesIO
from urllib.parse import urlsplit

from fat_fish.external_platform.image_publication import image_description
from fat_fish.integrations.text_files import fetch_bytes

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


async def publication_image(event, platform, allowed):
    parts = [part for part in event.get_messages() if type(part).__name__ == "Image"]
    if len(parts) != 1 or not await asyncio.to_thread(allowed):
        raise ValueError("Exactly one authorized native image required")
    part = parts[0]
    reference = getattr(part, "url", None) or getattr(part, "file", None)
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
    return await asyncio.to_thread(normalize_image, raw)


def normalize_image(raw):
    from PIL import Image, ImageOps

    if not 0 < len(raw) <= _INPUT_LIMIT:
        raise ValueError("Image exceeds input budget")
    try:
        with Image.open(BytesIO(raw), formats=("PNG", "JPEG", "WEBP")) as source:
            if (source.width * source.height > 8_000_000 or max(source.size) > 8192
                    or getattr(source, "n_frames", 1) != 1):
                raise ValueError("Image dimension or frame budget exceeded")
            oriented = ImageOps.exif_transpose(source)
            image = oriented.convert("RGBA" if "A" in oriented.getbands() or "transparency" in oriented.info else "RGB")
    except (OSError, Image.DecompressionBombError) as error:
        raise ValueError("Invalid publication image") from error
    image.info.clear()
    for size in (1600, 1024, 640):
        image.thumbnail((size, size))
        output = BytesIO()
        image.save(output, format="PNG")
        result = output.getvalue()
        if image_description(result) is not None:
            return result
    raise ValueError("Normalized image exceeds the publication size limit")
