"""Version-bound single-image dynamics with independent anonymous read-back."""

import asyncio
import hashlib
import json
import math
import re

from fat_fish.communication.model import NotSubmitted
from fat_fish.integrations.bilibili_read import dynamic_timestamp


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


def _mapping(parent, key):
    value = parent.get(key)
    return value if isinstance(value, dict) else {}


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
                    or self.ledger.image_asset(owner, operation, version, digest) != content
                    or self.ledger.operation_state(owner, operation, version, digest,
                                                   require_live_manual=True) != "unknown"):
                raise PermissionError("Publication authorization changed")
            stages[stage] = self.ledger.clock()

        try:
            receipt = await self.submit_image_checked(payload["body"], content, width=asset["width"],
                                                      height=asset["height"], authorize=check)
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
        if not isinstance(native_id, str) or not _ID.fullmatch(native_id) or not isinstance(image, str) or not _CDN.fullmatch(image):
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
        if not isinstance(response, dict) or type(response.get("code")) is not int or response["code"] != 0:
            return False
        item = _mapping(_mapping(response, "data"), "item")
        modules = _mapping(item, "modules")
        author = _mapping(modules, "module_author")
        dynamic = _mapping(modules, "module_dynamic")
        major = _mapping(dynamic, "major")
        published_at = dynamic_timestamp(author.get("pub_ts"))
        if (item.get("id_str") != native_id or item.get("type") != "DYNAMIC_TYPE_DRAW"
                or str(author.get("mid")) != self.account or _mapping(dynamic, "desc").get("text") != body
                or major.get("type") != "MAJOR_TYPE_DRAW" or published_at is None
                or not math.floor(submitted_at) <= published_at <= math.floor(now)):
            return False
        images = _mapping(major, "draw").get("items")
        if not isinstance(images, list) or len(images) != 1 or not isinstance(images[0], dict):
            return False
        remote = images[0]
        return (remote.get("src") == image and type(remote.get("width")) is int
                and type(remote.get("height")) is int and remote["width"] == asset["width"]
                and remote["height"] == asset["height"])
