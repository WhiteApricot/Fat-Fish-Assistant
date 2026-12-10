"""Prepare and reconcile exact, separately approved changes to published dynamics."""

import asyncio
from enum import StrEnum
import hashlib
import math
import re

from fat_fish.agents.codec import encode
from fat_fish.communication.model import NotSubmitted
from fat_fish.external_platform.image_publication import (
    MAX_PUBLICATION_IMAGES, image_description, image_group_description, pack_images,
    public_image_snapshot, valid_public_image,
)
from fat_fish.external_platform.publication import UnreconciledDynamicRevision
from fat_fish.integrations.bilibili_read import dynamic_evidence, resolve
from fat_fish.memory.experience import contains_secret


class DynamicRevisionStatus(StrEnum):
    NOT_CLAIMED = "not_claimed"
    TARGET_PENDING = "target_pending"
    NOT_SUBMITTED = "not_submitted"
    UNKNOWN = "unknown"
    ACCEPTED = "accepted"
    SUCCEEDED = "succeeded"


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
    return (text[0], text[1], []) if text else public_image_snapshot(
        detail, dynamic_id=dynamic_id, account=account)


def revision_images(payload):
    if "original_image" in payload:
        return [payload["original_image"]]
    return payload.get("original_images", [])


def revision_preview_assets(payload):
    if "preview_asset" in payload:
        return [payload["preview_asset"]]
    return payload.get("preview_assets", [])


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
                                 revision_images(prior["payload"])) or prior["payload"]["body"] == text):
            raise ValueError("Dynamic edit source or draft did not match")
        payload = {"kind": "bilibili_dynamic_edit", "account": self.account, "target": dynamic_id,
                   "previous_body": before[0], "published_at": before[1], "body": text}
        image = await self._preview_images(before[2], payload)
        if prior and revision_preview_assets(prior["payload"]) != revision_preview_assets(payload):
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
        image = await self._preview_images(before[2], payload)
        if not await asyncio.to_thread(authorize):
            raise PermissionError("Dynamic deletion authorization changed")
        return await asyncio.to_thread(self.ledger.save, owner, operation, payload, previous_version=0, image=image)

    async def _preview_images(self, references, payload):
        if not references:
            return None
        if self.read_image is None:
            raise ValueError("Image preview is unavailable")
        images, assets = [], []
        for reference in references:
            image = await self.read_image(reference["url"])
            asset = image_description(image)
            if asset is None:
                raise ValueError("Missing verifiable dynamic image")
            images.append(image)
            assets.append(asset)
        if len(images) == 1:
            payload.update(original_image=references[0], preview_asset=assets[0])
        else:
            payload.update(original_images=references, preview_assets=assets)
        return pack_images(images)

    async def _images_unchanged(self, payload):
        references = revision_images(payload)
        if not references:
            return True
        actual = {}
        try:
            await self._preview_images(references, actual)
        except (OSError, ValueError, ImportError):
            return False
        return revision_preview_assets(actual) == revision_preview_assets(payload)

    async def dispatch(self, owner, operation, version, digest, *, authorize,
                       defer_reconcile=False, receipt_scope=None, receipt_origin=None) -> DynamicRevisionStatus:
        if not await asyncio.to_thread(authorize):
            raise PermissionError("Dynamic edit authorization changed")
        candidate = await asyncio.to_thread(self.ledger.draft, owner, operation)
        if (candidate is None or candidate["version"] != version or candidate["digest"] != digest
                or not self._is_mutation(candidate["payload"])):
            return DynamicRevisionStatus.NOT_CLAIMED
        try:
            payload = await asyncio.to_thread(self.ledger.claim, owner, operation, version, digest,
                                              authorize=authorize, receipt_scope=receipt_scope, receipt_origin=receipt_origin)
        except UnreconciledDynamicRevision:
            return DynamicRevisionStatus.TARGET_PENDING
        if payload is None:
            return DynamicRevisionStatus.NOT_CLAIMED
        issued = False
        target = payload["target"]
        if not await self._images_unchanged(payload):
            saved = await asyncio.to_thread(self.ledger.record_not_submitted, owner, operation, version, digest, "preflight")
            return DynamicRevisionStatus.NOT_SUBMITTED if saved else DynamicRevisionStatus.UNKNOWN

        def accept(account):
            nonlocal issued
            if (issued or account != self.account or not authorize()
                    or self.ledger.operation_state(owner, operation, version, digest,
                                                   require_live_manual=True) != "unknown"
                    or (revision_images(payload)
                        and image_group_description(self.ledger.image_asset(owner, operation, version, digest))
                        != revision_preview_assets(payload))):
                raise PermissionError("Dynamic edit authorization changed")
            issued = self.ledger.remember_submission(owner, operation, version, digest,
                                                     native_id=target, account=account,
                                                     submitted_at=self.ledger.clock())
            if not issued:
                raise PermissionError("Dynamic edit lost its submission reservation")

        try:
            receipt = await self.submit_checked(payload, accept)
        except NotSubmitted as error:
            if issued:
                return DynamicRevisionStatus.UNKNOWN
            reason = str(error)
            reason = reason if reason in {"preflight", "revoked", "profile_of_tool", "invalid_text"} else "preflight"
            saved = await asyncio.to_thread(self.ledger.record_not_submitted, owner, operation, version, digest, reason)
            return DynamicRevisionStatus.NOT_SUBMITTED if saved else DynamicRevisionStatus.UNKNOWN
        except (OSError, ValueError):
            return DynamicRevisionStatus.UNKNOWN
        if not issued:
            return DynamicRevisionStatus.UNKNOWN
        accepted = False
        if (payload["kind"] == "bilibili_dynamic_delete" and isinstance(receipt, dict)
                and receipt.get("status") == "accepted" and isinstance(platform := receipt.get("platform"), dict)):
            accepted = await asyncio.to_thread(self.ledger.remember_delete_acceptance, owner, operation, version,
                                               digest, account=self.account, http_status=platform.get("http"),
                                               code=platform.get("code"))
        if defer_reconcile:
            return DynamicRevisionStatus.ACCEPTED if accepted else DynamicRevisionStatus.UNKNOWN
        return await self.reconcile(owner, operation, version, digest, authorize=authorize)

    async def reconcile(self, owner, operation, version, digest, *, authorize) -> DynamicRevisionStatus:
        if not await asyncio.to_thread(authorize):
            raise PermissionError("Dynamic edit receipt access revoked")
        pending = await asyncio.to_thread(self.ledger.pending_submission, owner, operation, version, digest)
        if pending is None:
            verified = await asyncio.to_thread(self.ledger.verified_submission, owner, operation, version, digest)
            if verified and self._is_mutation(verified[0]) and verified[2] == self.account:
                return DynamicRevisionStatus.SUCCEEDED
            return DynamicRevisionStatus.UNKNOWN
        payload, target, account, submitted = pending
        if not self._is_mutation(payload) or target != payload["target"] or account != self.account:
            return DynamicRevisionStatus.UNKNOWN
        deleting = payload["kind"] == "bilibili_dynamic_delete"
        accepted = deleting and await asyncio.to_thread(self.ledger.delete_accepted, owner, operation, version,
                                                        digest, account=account)
        unresolved = DynamicRevisionStatus.ACCEPTED if accepted else DynamicRevisionStatus.UNKNOWN
        try:
            detail = await self.reader(target)
        except (OSError, ValueError):
            return unresolved
        if deleting:
            # Missing content or HTTP 404 can also be a restricted or moderated post.
            matched = detail == {"http_status": 410, "dynamic_id": target, "authentication": "anonymous"}
        else:
            actual = public_revision_snapshot(detail, dynamic_id=target, account=account)
            matched = (actual == (payload["body"], payload["published_at"], revision_images(payload))
                       and await self._images_unchanged(payload))
        if not matched or not math.isfinite(submitted) or not 0 < submitted <= self.ledger.clock():
            return unresolved
        if not await asyncio.to_thread(authorize):
            raise PermissionError("Dynamic edit receipt access revoked")
        action = "delete" if deleting else "edit"
        recorded_body = payload["previous_body"] if deleting else payload["body"]
        evidence = "bili:" + encode({"action": action, "dynamic": target, "account": account,
                                     "body_sha256": hashlib.sha256(recorded_body.encode()).hexdigest(),
                                     "image_sha256": payload.get("preview_asset", {}).get("sha256"),
                                     **({"image_sha256s": [asset["sha256"] for asset in payload["preview_assets"]]}
                                        if "preview_assets" in payload else {}),
                                     "checked_at": self.ledger.clock()})
        settled = await asyncio.to_thread(self.ledger.settle, owner, operation, version, digest,
                                          succeeded=True, evidence=evidence)
        return DynamicRevisionStatus.SUCCEEDED if settled else unresolved

    def _is_edit(self, payload):
        return payload.get("kind") == "bilibili_dynamic_edit" and self._is_mutation(payload)

    def _is_mutation(self, payload):
        if (payload.get("account") != self.account or not isinstance(payload.get("target"), str)
                or not re.fullmatch(r"[1-9][0-9]{0,23}", payload["target"])
                or not isinstance(payload.get("previous_body"), str) or type(payload.get("published_at")) is not int):
            return False
        media_fields = payload.keys() & {"original_image", "preview_asset", "original_images", "preview_assets"}
        if media_fields:
            references, assets = revision_images(payload), revision_preview_assets(payload)
            if media_fields == {"original_images", "preview_assets"}:
                if not isinstance(references, list) or not 2 <= len(references) <= MAX_PUBLICATION_IMAGES:
                    return False
            elif media_fields != {"original_image", "preview_asset"}:
                return False
            if (not isinstance(assets, list) or len(assets) != len(references)
                    or not all(valid_public_image(reference) for reference in references)):
                return False
            for asset in assets:
                if (not isinstance(asset, dict) or set(asset) != {"sha256", "width", "height"}
                        or not isinstance(asset["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", asset["sha256"])
                        or any(type(asset[axis]) is not int or not 1 <= asset[axis] <= 1600
                               for axis in ("width", "height"))):
                    return False
        body = payload.get("body")
        if payload.get("kind") == "bilibili_dynamic_delete":
            return "body" in payload and body is None
        return (payload.get("kind") == "bilibili_dynamic_edit" and isinstance(body, str)
                and bool(body.strip()) and body != payload["previous_body"])
