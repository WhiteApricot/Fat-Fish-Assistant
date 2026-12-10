"""Claim a versioned comment approval and reconcile independently of submission."""

import asyncio
from dataclasses import asdict
import hashlib
import math

from fat_fish.agents.codec import encode
from fat_fish.communication.model import NotSubmitted
from fat_fish.external_platform.bili_comment_post import CommentIntent, public_comment_point


def comment_document(intent, account, *, experience_origin=None):
    payload = {"kind": "bilibili_comment", "account": account, **asdict(intent)}
    if experience_origin is not None:
        payload["experience_origin"] = experience_origin
    return payload


def comment_matches(row, intent, reply, account, submitted_at, now):
    return (isinstance(row, dict) and type(row.get("type")) is int and row["type"] == intent.comment_type
            and row.get("oid") == intent.oid and row.get("reply") == reply and row.get("root") == (intent.root or "0")
            and row.get("parent") == (intent.parent or "0") and row.get("author") == account
            and row.get("body") == intent.body and type(row.get("visibility")) is int and row["visibility"] == 0
            and type(row.get("created")) is int and math.floor(submitted_at) <= row["created"] <= math.floor(now))


class CommentPublication:
    def __init__(self, ledger, publisher):
        self.ledger = ledger
        self.publisher = publisher

    def _intent(self, payload):
        data = dict(payload)
        data.pop("experience_origin", None)
        if data.pop("kind", None) != "bilibili_comment" or data.pop("account", None) != self.publisher.account:
            return None
        try:
            return CommentIntent(**data)
        except (TypeError, ValueError):
            return None

    async def dispatch(self, owner, operation, version, digest, *, authorize, receipt_scope=None):
        draft = await asyncio.to_thread(self.ledger.draft, owner, operation)
        if (draft is None or draft["version"] != version or draft["digest"] != digest
                or self._intent(draft["payload"]) is None):
            return "not_claimed"
        payload = await asyncio.to_thread(self.ledger.claim, owner, operation, version, digest,
                                          authorize=authorize, receipt_scope=receipt_scope)
        if payload is None or (intent := self._intent(payload)) is None:
            return "not_claimed"
        return await self._dispatch(owner, operation, version, digest, intent, authorize=authorize, manual=True)

    async def dispatch_autonomous(self, owner, operation, intent, *, revision, experience_origin, authorize, reply_actor=None, card_effect=False, stranger_limit=3):
        payload = comment_document(intent, self.publisher.account, experience_origin=experience_origin)
        claim = await asyncio.to_thread(self.ledger.claim_autonomous_comment, owner, operation, payload,
                                        revision=revision, authorize=authorize, reply_actor=reply_actor, card_effect=card_effect, stranger_limit=stranger_limit)
        if claim is None:
            return {"state": "not_claimed"}
        version, digest = claim
        status = await self._dispatch(owner, operation, version, digest, intent, authorize=authorize, manual=False)
        return {"state": status, "operation": operation, "version": version, "fingerprint": digest}

    async def _dispatch(self, owner, operation, version, digest, intent, *, authorize, manual):
        submitted_at = None

        def check(account):
            nonlocal submitted_at
            if (submitted_at is not None or account != self.publisher.account or not authorize()
                    or self.ledger.operation_state(owner, operation, version, digest,
                                                   require_live_manual=manual) != "unknown"
                    or (not manual and self.ledger.has_unresolved_comments(account, excluding=operation))):
                raise PermissionError("Comment authorization revoked")
            if (not manual and intent.root is None
                    and not self.ledger.claim_automatic_top_level(account, intent, "review", operation)):
                raise PermissionError("Automatic top-level comment already claimed")
            submitted_at = self.ledger.clock()

        try:
            reply = await self.publisher.submit(intent, check)
        except NotSubmitted as error:
            if submitted_at is not None:
                return "unknown"
            reason = str(error) if str(error) in {"preflight", "profile_of_tool", "revoked"} else "preflight"
            saved = await asyncio.to_thread(self.ledger.record_not_submitted, owner, operation,
                                            version, digest, reason)
            return "not_submitted" if saved else "unknown"
        except (OSError, ValueError):
            return "unknown"
        if submitted_at is None or not CommentIntent._id(reply):
            return "unknown"
        saved = await asyncio.to_thread(self.ledger.remember_submission, owner, operation, version, digest,
                                        native_id=reply, account=self.publisher.account, submitted_at=submitted_at)
        if not saved:
            return "unknown"
        try:
            return await self.reconcile(owner, operation, version, digest, authorize=authorize)
        except PermissionError:
            if manual:
                raise
            return "unknown"

    async def reconcile(self, owner, operation, version, digest, *, authorize):
        if not await asyncio.to_thread(authorize):
            raise PermissionError("Comment reconciliation revoked")
        pending = await asyncio.to_thread(self.ledger.pending_submission, owner, operation, version, digest)
        if pending is None:
            verified = await asyncio.to_thread(self.ledger.verified_submission, owner, operation, version, digest)
            if verified and self._intent(verified[0]) is not None and verified[2] == self.publisher.account:
                return "succeeded"
            return "unknown"
        payload, reply, account, submitted_at = pending
        intent = self._intent(payload)
        if intent is None or account != self.publisher.account:
            return "unknown"
        try:
            row = await self.publisher.read_public(intent, reply)
            if (intent.parent is not None and intent.parent != intent.root and isinstance(row, dict)
                    and isinstance(body := row.get("body"), str) and body.startswith("回复 @")
                    and body.endswith(intent.body) and body != intent.body
                    and comment_matches({**row, "body": intent.body}, intent, reply, account, submitted_at,
                                        self.ledger.clock())):
                # Bilibili can prepend the addressed username when displaying a nested reply.
                parent = await self.publisher.read_public(intent, intent.parent)
                if public_comment_point(parent, intent, intent.parent, intent.root):
                    name = parent.get("author_name")
                    if isinstance(name, str) and name and body == f"回复 @{name} :{intent.body}":
                        row = {**row, "body": intent.body}
        except (OSError, ValueError):
            return "unknown"
        now = self.ledger.clock()
        if not comment_matches(row, intent, reply, account, submitted_at, now):
            return "unknown"
        if not await asyncio.to_thread(authorize):
            raise PermissionError("Comment reconciliation revoked")
        evidence = "bili:" + encode({"target": intent.target, "reply": reply, "account": account,
                                     "checked_at": now, "published_at": row["created"],
                                     "body_sha256": hashlib.sha256(intent.body.encode()).hexdigest()})
        settled = await asyncio.to_thread(self.ledger.settle, owner, operation, version, digest,
                                          succeeded=True, evidence=evidence)
        return "succeeded" if settled else "unknown"
