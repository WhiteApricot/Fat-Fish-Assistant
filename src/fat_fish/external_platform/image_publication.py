"""Version-bound single-image dynamics with independent anonymous read-back."""

import asyncio
import hashlib
from io import BytesIO
import json
import math
import re

from fat_fish.communication.model import NotSubmitted
from fat_fish.external_platform.bili_dynamic_post import DynamicCsrfRejected
from fat_fish.integrations.bilibili_read import dynamic_timestamp
from fat_fish.memory.experience import contains_secret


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


def public_image_url(value):
    return isinstance(value, str) and _CDN.fullmatch(value) is not None

def normalize_image(raw):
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
    for size in (1600, 1024, 640):
        image.thumbnail((size, size))
        output = BytesIO()
        image.save(output, format="PNG")
        result = output.getvalue()
        if image_description(result) is not None:
            return result
    raise ValueError("Normalized image exceeds the publication size limit")


def _mapping(parent, key):
    value = parent.get(key)
    return value if isinstance(value, dict) else {}


def public_single_image_snapshot(detail, *, dynamic_id, account):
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
    if not isinstance(entries, list) or len(entries) != 1 or not isinstance(entries[0], dict):
        return None
    picture = entries[0]
    src = picture.get("src")
    url = picture.get("url")
    if src and url and src != url:
        return None
    image = {"url": src or url, "width": picture.get("width"), "height": picture.get("height")}
    return (body, published, image) if valid_public_image(image) else None


def valid_public_image(image):
    return (isinstance(image, dict) and set(image) == {"url", "width", "height"}
            and public_image_url(image["url"])
            and all(type(image[axis]) is int and 1 <= image[axis] <= 1600 for axis in ("width", "height")))


class ImagePublication:
    def __init__(self, ledger, submit_image_checked, read_public_detail, account):
        if not isinstance(account, str) or not _ID.fullmatch(account):
            raise ValueError("Invalid bound publication account")
        self.ledger = ledger
        self.submit_image_checked = submit_image_checked
        self.read_public_detail = read_public_detail
        self.account = account

    def _asset(self, payload):
        if (set(payload) != {"body", "audience", "media", "account", "kind"}
                or payload["kind"] != "bilibili_dynamic_image" or payload["account"] != self.account
                or payload["audience"] != "public" or not isinstance(payload["body"], str)
                or not payload["body"].strip() or not isinstance(payload["media"], list)
                or len(payload["media"]) != 1 or not isinstance(payload["media"][0], dict)):
            return None
        asset = payload["media"][0]
        if (set(asset) != {"sha256", "width", "height"} or not isinstance(asset["sha256"], str)
                or not re.fullmatch(r"[a-f0-9]{64}", asset["sha256"])
                or any(type(asset[axis]) is not int or not 1 <= asset[axis] <= 1600
                       for axis in ("width", "height"))):
            return None
        return asset

    async def dispatch_manual(self, owner, operation, version, digest, *, content, authorize):
        candidate = await asyncio.to_thread(self.ledger.draft, owner, operation)
        if not candidate or candidate["version"] != version or candidate["digest"] != digest:
            return "not_claimed"
        asset = self._asset(candidate["payload"])
        if asset is None or asset != image_description(content):
            return "not_claimed"
        payload = await asyncio.to_thread(self.ledger.claim, owner, operation, version, digest, authorize=authorize)
        if payload is None:
            return "not_claimed"
        stages = {}

        def check(account, stage):
            expected = "upload" if not stages else "create"
            if (account != self.account or stage in stages or stage != expected or not authorize()
                    or self.ledger.image_asset(owner, operation, version, digest) != content):
                raise PermissionError("Publication authorization changed")
            released_at = self.ledger.release_image_stage(owner, operation, version, digest, stage)
            if released_at is None:
                raise PermissionError("Publication stage is no longer available")
            stages[stage] = released_at

        try:
            receipt = await self.submit_image_checked(payload["body"], content, width=asset["width"],
                                                      height=asset["height"], authorize=check)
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
        native_id, image = receipt.get("id"), receipt.get("image")
        if not isinstance(native_id, str) or not _ID.fullmatch(native_id) or not public_image_url(image):
            return "unknown"
        if not await asyncio.to_thread(self.ledger.remember_submission, owner, operation, version, digest,
                                       native_id=native_id, account=self.account, submitted_at=stages["create"],
                                       remote_image=image):
            return "unknown"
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
        asset = self._asset(payload)
        image = await asyncio.to_thread(self.ledger.pending_image_submission, owner, operation, version, digest)
        if asset is None or image is None:
            return "unknown"
        try:
            response = await self.read_public_detail(native_id)
        except (OSError, ValueError):
            return "unknown"
        now = self.ledger.clock()
        if not self._matches(response, native_id, payload["body"], image, asset, submitted_at, now):
            return "unknown"
        if not authorize():
            raise PermissionError("Publication receipt access revoked")
        evidence = json.dumps({"dynamic": native_id, "account": account, "checked_at": now,
                               "body_sha256": hashlib.sha256(payload["body"].encode()).hexdigest(),
                               "image": image, **asset}, ensure_ascii=False)
        settled = await asyncio.to_thread(self.ledger.settle, owner, operation, version, digest,
                                          succeeded=True, evidence="bili:" + evidence)
        return "succeeded" if settled else "unknown"

    def _matches(self, response, native_id, body, image, asset, submitted_at, now):
        snapshot = public_single_image_snapshot(response, dynamic_id=native_id, account=self.account)
        if not snapshot:
            return False
        caption, published, picture = snapshot
        expected = {"url": image, "width": asset["width"], "height": asset["height"]}
        return (caption == body and picture == expected
                and math.floor(submitted_at) <= published <= math.floor(now))
