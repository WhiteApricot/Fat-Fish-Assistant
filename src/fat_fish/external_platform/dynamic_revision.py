"""Prepare and reconcile exact, separately approved changes to published dynamics."""

import asyncio
import hashlib
import math
import re

from fat_fish.agents.codec import encode
from fat_fish.communication.model import NotSubmitted
from fat_fish.external_platform.image_publication import (
    image_description, public_single_image_snapshot, valid_public_image,
)
from fat_fish.integrations.bilibili_read import dynamic_evidence, resolve
from fat_fish.memory.experience import contains_secret


def public_text_snapshot(detail, *, dynamic_id, account):
    reference = resolve(f"https://www.bilibili.com/opus/{dynamic_id}")
    if reference is None or reference.native_id != dynamic_id:
        return None
    evidence = dynamic_evidence(reference, detail)
    metadata = evidence.get("metadata", {})
    if (evidence["status"] != "complete" or metadata.get("author_id") != account
            or metadata.get("published_at") is None or contains_secret(evidence.get("text"))):
        return None
    return evidence["text"], metadata["published_at"]


def public_revision_snapshot(detail, *, dynamic_id, account):
    text = public_text_snapshot(detail, dynamic_id=dynamic_id, account=account)
    return (text[0], text[1], None) if text else public_single_image_snapshot(
        detail, dynamic_id=dynamic_id, account=account)


class DynamicRevision:
    def __init__(self, ledger, reader, submit_checked, *, account, read_image=None):
        if not isinstance(account, str) or not re.fullmatch(r"[1-9][0-9]{0,23}", account):
            raise ValueError("Invalid dynamic revision account")
        self.ledger = ledger
        self.reader = reader
        self.read_image = read_image
        self.submit_checked = submit_checked
        self.account = account

    async def prepare_edit(self, owner, operation, dynamic_id, text, *, authorize, previous_version=0):
        if (not isinstance(text, str) or not text.strip() or len(text.encode("utf-8")) > 1500
                or text.startswith("--") or contains_secret(text)):
            raise ValueError("Edit requires bounded public text")
        if not await asyncio.to_thread(authorize):
            raise PermissionError("Dynamic edit authorization changed")
        prior = None
        if previous_version:
            prior = await asyncio.to_thread(self.ledger.draft, owner, operation)
            if (prior is None or prior["version"] != previous_version or not self._is_edit(prior["payload"])
                    or prior["payload"]["target"] != dynamic_id):
                raise ValueError("Dynamic edit version changed")
        detail = await self.reader(dynamic_id)
        before = public_revision_snapshot(detail, dynamic_id=dynamic_id, account=self.account)
        text = text.replace("\r\n", "\n")
        if before is None or before[0] == text:
            raise ValueError("No verifiable new text for a Bot-owned dynamic")
        if prior and (before != (prior["payload"]["previous_body"], prior["payload"]["published_at"],
                                 prior["payload"].get("original_image")) or prior["payload"]["body"] == text):
            raise ValueError("Dynamic edit source or draft did not match")
        payload = {"kind": "bilibili_dynamic_edit", "account": self.account, "target": dynamic_id,
                   "previous_body": before[0], "published_at": before[1], "body": text}
        image = await self._preview_image(before[2], payload)
        if prior and prior["payload"].get("preview_asset") != payload.get("preview_asset"):
            raise ValueError("Dynamic image changed after the original preview")
        if not await asyncio.to_thread(authorize):
            raise PermissionError("Dynamic edit authorization changed")
        return await asyncio.to_thread(self.ledger.save, owner, operation, payload,
                                       previous_version=previous_version, image=image)

    async def prepare_delete(self, owner, operation, dynamic_id, *, authorize):
        if not await asyncio.to_thread(authorize):
            raise PermissionError("Dynamic deletion authorization changed")
        detail = await self.reader(dynamic_id)
        before = public_revision_snapshot(detail, dynamic_id=dynamic_id, account=self.account)
        if before is None:
            raise ValueError("Deletion requires an independently verified Bot-owned public dynamic")
        payload = {"kind": "bilibili_dynamic_delete", "account": self.account, "target": dynamic_id,
                   "previous_body": before[0], "published_at": before[1], "body": None}
        image = await self._preview_image(before[2], payload)
        if not await asyncio.to_thread(authorize):
            raise PermissionError("Dynamic deletion authorization changed")
        return await asyncio.to_thread(self.ledger.save, owner, operation, payload, previous_version=0, image=image)

    async def _preview_image(self, reference, payload):
        if reference is None:
            return None
        if self.read_image is None:
            raise ValueError("Image preview is unavailable")
        image = await self.read_image(reference["url"])
        asset = image_description(image)
        if asset is None:
            raise ValueError("Missing verifiable dynamic image")
        payload.update(original_image=reference, preview_asset=asset)
        return image

    async def _image_unchanged(self, payload):
        reference = payload.get("original_image")
        if reference is None:
            return True
        actual = {}
        try:
            await self._preview_image(reference, actual)
        except (OSError, ValueError, ImportError):
            return False
        return actual["preview_asset"] == payload["preview_asset"]

    async def dispatch(self, owner, operation, version, digest, *, authorize):
        if not await asyncio.to_thread(authorize):
            raise PermissionError("Dynamic edit authorization changed")
        candidate = await asyncio.to_thread(self.ledger.draft, owner, operation)
        if (candidate is None or candidate["version"] != version or candidate["digest"] != digest
                or not self._is_mutation(candidate["payload"])):
            return "not_claimed"
        payload = await asyncio.to_thread(self.ledger.claim, owner, operation, version, digest, authorize=authorize)
        if payload is None:
            return "not_claimed"
        issued = False
        target = payload["target"]
        if not await self._image_unchanged(payload):
            saved = await asyncio.to_thread(self.ledger.record_not_submitted, owner, operation, version, digest, "preflight")
            return "not_submitted" if saved else "unknown"

        def accept(account):
            nonlocal issued
            if (issued or account != self.account or not authorize()
                    or self.ledger.operation_state(owner, operation, version, digest,
                                                   require_live_manual=True) != "unknown"
                    or ("original_image" in payload
                        and image_description(self.ledger.image_asset(owner, operation, version, digest))
                        != payload["preview_asset"])):
                raise PermissionError("Dynamic edit authorization changed")
            issued = self.ledger.remember_submission(owner, operation, version, digest,
                                                     native_id=target, account=account,
                                                     submitted_at=self.ledger.clock())
            if not issued:
                raise PermissionError("Dynamic edit lost its submission reservation")

        try:
            await self.submit_checked(payload, accept)
        except NotSubmitted as error:
            if issued:
                return "unknown"
            reason = str(error)
            reason = reason if reason in {"preflight", "revoked", "profile_of_tool", "invalid_text"} else "preflight"
            saved = await asyncio.to_thread(self.ledger.record_not_submitted, owner, operation, version, digest, reason)
            return "not_submitted" if saved else "unknown"
        except (OSError, ValueError):
            return "unknown"
        if not issued:
            return "unknown"
        return await self.reconcile(owner, operation, version, digest, authorize=authorize)

    async def reconcile(self, owner, operation, version, digest, *, authorize):
        if not await asyncio.to_thread(authorize):
            raise PermissionError("Dynamic edit receipt access revoked")
        pending = await asyncio.to_thread(self.ledger.pending_submission, owner, operation, version, digest)
        if pending is None:
            verified = await asyncio.to_thread(self.ledger.verified_submission, owner, operation, version, digest)
            return "succeeded" if verified and self._is_mutation(verified[0]) and verified[2] == self.account else "unknown"
        payload, target, account, submitted = pending
        if not self._is_mutation(payload) or target != payload["target"] or account != self.account:
            return "unknown"
        try:
            detail = await self.reader(target)
        except (OSError, ValueError):
            return "unknown"
        deleting = payload["kind"] == "bilibili_dynamic_delete"
        if deleting:
            # Missing content or HTTP 404 can also be a restricted or moderated post.
            matched = detail == {"http_status": 410, "dynamic_id": target, "authentication": "anonymous"}
        else:
            actual = public_revision_snapshot(detail, dynamic_id=target, account=account)
            matched = (actual == (payload["body"], payload["published_at"], payload.get("original_image"))
                       and await self._image_unchanged(payload))
        if not matched or not math.isfinite(submitted) or not 0 < submitted <= self.ledger.clock():
            return "unknown"
        if not await asyncio.to_thread(authorize):
            raise PermissionError("Dynamic edit receipt access revoked")
        action = "delete" if deleting else "edit"
        recorded_body = payload["previous_body"] if deleting else payload["body"]
        evidence = "bili:" + encode({"action": action, "dynamic": target, "account": account,
                                     "body_sha256": hashlib.sha256(recorded_body.encode()).hexdigest(),
                                     "image_sha256": payload.get("preview_asset", {}).get("sha256"),
                                     "checked_at": self.ledger.clock()})
        settled = await asyncio.to_thread(self.ledger.settle, owner, operation, version, digest,
                                          succeeded=True, evidence=evidence)
        return "succeeded" if settled else "unknown"

    def _is_edit(self, payload):
        return payload.get("kind") == "bilibili_dynamic_edit" and self._is_mutation(payload)

    def _is_mutation(self, payload):
        if (payload.get("account") != self.account or not isinstance(payload.get("target"), str)
                or not re.fullmatch(r"[1-9][0-9]{0,23}", payload["target"])
                or not isinstance(payload.get("previous_body"), str) or type(payload.get("published_at")) is not int):
            return False
        if "original_image" in payload or "preview_asset" in payload:
            asset = payload.get("preview_asset")
            if (not valid_public_image(payload.get("original_image")) or not isinstance(asset, dict)
                    or set(asset) != {"sha256", "width", "height"}
                    or not isinstance(asset["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", asset["sha256"])
                    or any(type(asset[axis]) is not int or not 1 <= asset[axis] <= 1600 for axis in ("width", "height"))):
                return False
        body = payload.get("body")
        if payload.get("kind") == "bilibili_dynamic_delete":
            return "body" in payload and body is None
        return (payload.get("kind") == "bilibili_dynamic_edit" and isinstance(body, str)
                and bool(body.strip()) and body != payload["previous_body"])
