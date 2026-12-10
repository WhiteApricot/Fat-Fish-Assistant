"""Version-bound image dynamics with independent anonymous read-back."""

import asyncio
import hashlib
from io import BytesIO
import json
import math
import re
from zlib import crc32
from uuid import uuid4

from fat_fish.communication.model import NotSubmitted
from fat_fish.external_platform.bili_dynamic_post import DynamicCsrfRejected
from fat_fish.integrations.bilibili_read import dynamic_timestamp
from fat_fish.memory.experience import contains_secret


MAX_PUBLICATION_IMAGES = 3
_IMAGE_BUNDLE = b"FFA-PNG-1\0"

_ID = re.compile(r"[1-9][0-9]{0,23}")
_CDN = re.compile(r"https://i[012]\.hdslb\.com/bfs/new_dyn/[a-zA-Z0-9/_-]+\.(?:png|jpg|jpeg|webp)")


def image_description(content):
    if (not isinstance(content, bytes) or not 32 <= len(content) <= 1024 * 1024
            or not content.startswith(b"\x89PNG\r\n\x1a\n") or content[12:16] != b"IHDR"):
        return None
    width = int.from_bytes(content[16:20], "big")
    height = int.from_bytes(content[20:24], "big")
    if not 1 <= min(width, height) or max(width, height) > 1600:
        return None
    return {"sha256": hashlib.sha256(content).hexdigest(), "width": width, "height": height}


def pack_images(images):
    if not 1 <= len(images) <= MAX_PUBLICATION_IMAGES or any(image_description(item) is None for item in images):
        raise ValueError("Invalid publication image group")
    if len(images) == 1:
        return images[0]
    return _IMAGE_BUNDLE + bytes([len(images)]) + b"".join(
        len(item).to_bytes(4, "big") + item for item in images)


def unpack_images(content):
    if image_description(content) is not None:
        return (content,)
    if not isinstance(content, bytes) or not content.startswith(_IMAGE_BUNDLE) or len(content) <= len(_IMAGE_BUNDLE):
        return ()
    position = len(_IMAGE_BUNDLE) + 1
    count = content[position - 1]
    if not 2 <= count <= MAX_PUBLICATION_IMAGES:
        return ()
    images = []
    for _ in range(count):
        length = int.from_bytes(content[position:position + 4], "big")
        position += 4
        item = content[position:position + length]
        if len(item) != length or image_description(item) is None:
            return ()
        images.append(item)
        position += length
    return tuple(images) if position == len(content) else ()


def image_group_description(content):
    return [image_description(item) for item in unpack_images(content)]


def public_image_url(value):
    return isinstance(value, str) and _CDN.fullmatch(value) is not None


def _canonical_public_image_url(value):
    if isinstance(value, str) and value.startswith("http://"):
        value = "https://" + value[7:]
    return value if public_image_url(value) else None

def _decode_static_image(raw):
    from PIL import Image, ImageOps

    if not 0 < len(raw) <= 3 * 1024 * 1024:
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
    return image


def normalize_image(raw):
    image = _decode_static_image(raw)
    for size in (1600, 1024, 640):
        image.thumbnail((size, size))
        output = BytesIO()
        image.save(output, format="PNG")
        result = output.getvalue()
        if image_description(result) is not None:
            return result
    raise ValueError("Normalized image exceeds the publication size limit")


_PNG_CHUNK_BOUNDS = {
    b"IHDR": (13, 13), b"PLTE": (3, 768), b"IDAT": (0, 1024 * 1024),
    b"IEND": (0, 0), b"tRNS": (1, 256), b"gAMA": (4, 4),
    b"cHRM": (32, 32), b"sRGB": (1, 1),
}


def _safe_original_png(raw):
    if image_description(raw) is None:
        return False
    view = memoryview(raw)
    offset = 8
    while offset + 12 <= len(raw):
        length = int.from_bytes(view[offset:offset + 4], "big")
        chunk = raw[offset + 4:offset + 8]
        end = offset + 8 + length
        bounds = _PNG_CHUNK_BOUNDS.get(chunk)
        if (bounds is None or not bounds[0] <= length <= bounds[1] or end + 4 > len(raw)
                or crc32(view[offset + 4:end]) != int.from_bytes(view[end:end + 4], "big")):
            return False
        if chunk == b"IEND":
            return end + 4 == len(raw)
        offset = end + 4
    return False


def prepare_publication_image(raw):
    """Keep a safe native PNG or choose a lossless PNG near the upload limits."""
    image = _decode_static_image(raw)
    if _safe_original_png(raw):
        return raw

    def encode(side):
        from PIL import Image

        candidate = image.copy()
        candidate.thumbnail((side, side), Image.Resampling.LANCZOS)
        output = BytesIO()
        candidate.save(output, format="PNG", optimize=True)
        return output.getvalue()

    ceiling = min(1600, max(image.size))
    result = encode(ceiling)
    if image_description(result) is not None:
        return result

    # A 256px RGBA candidate fits the byte budget even without effective compression.
    # Refine the resolution with bounded work and always keep the best verified result.
    if ceiling <= 256:
        raise ValueError("Publication image exceeds the upload size limit")
    low, high = 256, ceiling - 1
    best = encode(low)
    if image_description(best) is None:
        raise ValueError("Publication image exceeds the upload size limit")
    for _ in range(6):
        if low >= high:
            break
        side = (low + high + 1) // 2
        candidate = encode(side)
        if image_description(candidate) is not None:
            low, best = side, candidate
        else:
            high = side - 1
    return best


def _mapping(parent, key):
    value = parent.get(key)
    return value if isinstance(value, dict) else {}


def public_image_snapshot(detail, *, dynamic_id, account):
    if not isinstance(detail, dict) or type(detail.get("code")) is not int or detail["code"] != 0:
        return None
    item = _mapping(_mapping(detail, "data"), "item")
    modules = _mapping(item, "modules")
    author = _mapping(modules, "module_author")
    dynamic = _mapping(modules, "module_dynamic")
    body = _mapping(dynamic, "desc").get("text")
    published = dynamic_timestamp(author.get("pub_ts"))
    if (item.get("id_str") != dynamic_id or item.get("type") != "DYNAMIC_TYPE_DRAW"
            or str(author.get("mid")) != account or published is None or item.get("orig")
            or dynamic.get("additional") is not None or not isinstance(body, str)
            or len(body.encode()) > 1500 or contains_secret(body)):
        return None
    major = _mapping(dynamic, "major")
    if major.get("type") == "MAJOR_TYPE_DRAW":
        entries = _mapping(major, "draw").get("items")
    elif major.get("type") == "MAJOR_TYPE_OPUS":
        opus = _mapping(major, "opus")
        if opus.get("title") or _mapping(opus, "summary").get("text", body) != body:
            return None
        entries = opus.get("pics")
    else:
        return None
    if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_PUBLICATION_IMAGES:
        return None
    images = []
    for picture in entries:
        if not isinstance(picture, dict):
            return None
        raw_src, raw_url = picture.get("src"), picture.get("url")
        src, url = _canonical_public_image_url(raw_src), _canonical_public_image_url(raw_url)
        if (raw_src and not src) or (raw_url and not url) or (src and url and src != url):
            return None
        image = {"url": src or url, "width": picture.get("width"), "height": picture.get("height")}
        if not valid_public_image(image):
            return None
        images.append(image)
    return body, published, images


def public_single_image_snapshot(detail, *, dynamic_id, account):
    snapshot = public_image_snapshot(detail, dynamic_id=dynamic_id, account=account)
    if snapshot and len(snapshot[2]) == 1:
        return snapshot[0], snapshot[1], snapshot[2][0]
    return None


def valid_public_image(image):
    return (isinstance(image, dict) and set(image) == {"url", "width", "height"}
            and public_image_url(image["url"])
            and all(type(image[axis]) is int and 1 <= image[axis] <= 1600 for axis in ("width", "height")))


class ImagePublication:
    def __init__(self, ledger, submit_image_checked, read_public_detail, account, *, submit_images_checked=None):
        if not isinstance(account, str) or not _ID.fullmatch(account):
            raise ValueError("Invalid bound publication account")
        self.ledger = ledger
        self.submit_image_checked = submit_image_checked
        self.submit_images_checked = submit_images_checked
        self.read_public_detail = read_public_detail
        self.account = account

    def _asset(self, payload):
        if (set(payload) != {"body", "audience", "media", "account", "kind"}
                or payload["kind"] != "bilibili_dynamic_image" or payload["account"] != self.account
                or payload["audience"] != "public" or not isinstance(payload["body"], str)
                or not payload["body"].strip() or not isinstance(payload["media"], list)
                or not 1 <= len(payload["media"]) <= MAX_PUBLICATION_IMAGES):
            return None
        for asset in payload["media"]:
            if (not isinstance(asset, dict) or set(asset) != {"sha256", "width", "height"}
                    or not isinstance(asset["sha256"], str) or not re.fullmatch(r"[a-f0-9]{64}", asset["sha256"])
                    or any(type(asset[axis]) is not int or not 1 <= asset[axis] <= 1600
                           for axis in ("width", "height"))):
                return None
        return payload["media"]

    async def dispatch_manual(self, owner, operation, version, digest, *, content, authorize, on_claim=None,
                              defer_reconcile=False, receipt_scope=None, receipt_origin=None):
        candidate = await asyncio.to_thread(self.ledger.draft, owner, operation)
        if not candidate or candidate["version"] != version or candidate["digest"] != digest:
            return "not_claimed"
        assets = self._asset(candidate["payload"])
        if not assets or assets != image_group_description(content) or (len(assets) > 1 and self.submit_images_checked is None):
            return "not_claimed"
        execution = uuid4().hex
        payload = await asyncio.to_thread(self.ledger.claim, owner, operation, version, digest,
                                          authorize=authorize, image_execution=execution, receipt_scope=receipt_scope,
                                          receipt_origin=receipt_origin)
        if payload is None:
            return "not_claimed"
        stages = {}
        uploaded = 0

        def check(account, stage):
            nonlocal uploaded
            expected = "upload" if uploaded < len(assets) else "create"
            if (account != self.account or "create" in stages or stage != expected or not authorize()
                    or self.ledger.image_asset(owner, operation, version, digest) != content):
                raise PermissionError("Publication authorization changed")
            released_at = self.ledger.release_image_stage(owner, operation, version, digest, stage,
                                                         execution=execution, repeat_upload=stage == "upload" and uploaded > 0)
            if released_at is None:
                raise PermissionError("Publication stage is no longer available")
            stages.setdefault(stage, released_at)
            if stage == "upload":
                uploaded += 1

        try:
            if on_claim is not None:
                await on_claim()
            if len(assets) == 1:
                asset = assets[0]
                receipt = await self.submit_image_checked(payload["body"], content, width=asset["width"],
                                                          height=asset["height"], authorize=check)
            else:
                receipt = await self.submit_images_checked(payload["body"], unpack_images(content), authorize=check)
        except DynamicCsrfRejected as error:
            if "create" not in stages:
                return "unknown"
            settled = await asyncio.to_thread(self.ledger.settle, owner, operation,
                                              version, digest, succeeded=False, evidence=error.evidence)
            return "failed" if settled else "unknown"
        except NotSubmitted as error:
            if stages:
                return "unknown"
            reason = str(error)
            reason = reason if reason in {"preflight", "profile_of_tool", "revoked"} else "preflight"
            settled = await asyncio.to_thread(self.ledger.record_not_submitted, owner, operation,
                                              version, digest, reason)
            return "not_submitted" if settled else "unknown"
        except (OSError, ValueError):
            return "unknown"
        if "create" not in stages or not isinstance(receipt, dict):
            return "unknown"
        native_id = receipt.get("id")
        images = [receipt.get("image")] if len(assets) == 1 else receipt.get("images")
        if (not isinstance(native_id, str) or not _ID.fullmatch(native_id) or not isinstance(images, list)
                or len(images) != len(assets) or not all(map(public_image_url, images))):
            return "unknown"
        image = images[0] if len(images) == 1 else json.dumps(images, separators=(",", ":"))
        if not await asyncio.to_thread(self.ledger.remember_submission, owner, operation, version, digest,
                                       native_id=native_id, account=self.account, submitted_at=stages["create"],
                                       remote_image=image):
            return "unknown"
        if defer_reconcile:
            return "accepted"
        return await self.reconcile(owner, operation, version, digest, authorize=authorize)

    async def reconcile(self, owner, operation, version, digest, *, authorize):
        if not authorize():
            raise PermissionError("Publication receipt access revoked")
        state = await asyncio.to_thread(self.ledger.operation_state, owner, operation, version, digest)
        if state != "unknown":
            return state or "not_claimed"
        pending = await asyncio.to_thread(self.ledger.pending_submission, owner, operation, version, digest)
        if not pending or pending[2] != self.account:
            return "unknown"
        payload, native_id, account, submitted_at = pending
        assets = self._asset(payload)
        image = await asyncio.to_thread(self.ledger.pending_image_submission, owner, operation, version, digest)
        if not assets or not image:
            return "unknown"
        try:
            urls = [image] if len(assets) == 1 else json.loads(image)
        except (TypeError, ValueError):
            return "unknown"
        if not isinstance(urls, list) or len(urls) != len(assets) or not all(map(public_image_url, urls)):
            return "unknown"
        try:
            response = await self.read_public_detail(native_id)
        except (OSError, ValueError):
            return "unknown"
        now = self.ledger.clock()
        if not self._matches(response, native_id, payload["body"], urls, assets, submitted_at, now):
            return "unknown"
        if not authorize():
            raise PermissionError("Publication receipt access revoked")
        proof = ({"image": urls[0], **assets[0]} if len(assets) == 1
                 else {"images": [{"url": url, **asset} for url, asset in zip(urls, assets, strict=True)]})
        evidence = json.dumps({"dynamic": native_id, "account": account, "checked_at": now,
                               "body_sha256": hashlib.sha256(payload["body"].encode()).hexdigest(),
                               **proof}, ensure_ascii=False)
        settled = await asyncio.to_thread(self.ledger.settle, owner, operation, version, digest,
                                          succeeded=True, evidence="bili:" + evidence)
        return "succeeded" if settled else "unknown"

    def _matches(self, response, native_id, body, urls, assets, submitted_at, now):
        snapshot = public_image_snapshot(response, dynamic_id=native_id, account=self.account)
        if not snapshot:
            return False
        caption, published, pictures = snapshot
        expected = [{"url": url, "width": asset["width"], "height": asset["height"]}
                    for url, asset in zip(urls, assets, strict=True)]
        return (caption == body and pictures == expected
                and math.floor(submitted_at) <= published <= math.floor(now))
