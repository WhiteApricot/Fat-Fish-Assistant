"""Connect one authorized publication dispatch and a separate public receipt lookup."""

import asyncio
from copy import deepcopy
from datetime import datetime
import re

from fat_fish.agents.bili_whale import verified_text_dynamic
from fat_fish.communication.model import NotSubmitted
from fat_fish.external_platform.bili_dynamic_post import DynamicCsrfRejected


class TextPublication:
    def __init__(self, ledger, submit_text_checked, read_public_detail, account):
        if not isinstance(account, str) or not re.fullmatch(r"[1-9][0-9]{0,31}", account):
            raise ValueError("Invalid bound publication account")
        self.ledger = ledger
        self.submit_text_checked = submit_text_checked
        self.read_public_detail = read_public_detail
        self.account = account

    async def dispatch_manual(self, owner, operation, version, digest, *, authorize, receipt_scope=None,
                              receipt_origin=None):
        candidate = await asyncio.to_thread(self.ledger.draft, owner, operation)
        if (candidate is None or candidate["version"] != version or candidate["digest"] != digest
                or self._public_text(candidate["payload"]) is None):
            return "not_claimed"
        payload = await asyncio.to_thread(self.ledger.claim, owner, operation, version, digest,
                                          authorize=authorize, receipt_scope=receipt_scope, receipt_origin=receipt_origin)
        if payload is None:
            return "not_claimed"
        def authorize_dispatch():
            return (authorize() and self.ledger.operation_state(owner, operation, version, digest,
                                                                 require_live_manual=True) == "unknown")

        return await self._dispatch(owner, operation, version, digest, payload, authorize_dispatch,
                                    authorize_receipt=authorize)

    async def dispatch_daily(self, owner, operation, payload, *, revision, scope, verify, authorize):
        payload = deepcopy(payload)
        if self._public_text(payload) is None:
            raise ValueError("Daily publication requires public text")
        reservation = None

        def verify_intent(document, current_scope, local_day, zone):
            nonlocal reservation
            if authorize() and verify(document, current_scope, local_day, zone):
                reservation = local_day, zone
                return True
            return False

        claim = await asyncio.to_thread(self.ledger.claim_daily, owner, operation, payload,
                                        revision=revision, scope=scope, verify=verify_intent)
        if claim is None or reservation is None:
            return "not_claimed"
        version, digest = claim
        local_day, zone = reservation

        def grant_current():
            grant = self.ledger.daily_policy(owner)
            return (authorize() and grant is not None and grant["enabled"]
                    and grant["revision"] == revision and scope in grant["scopes"]
                    and datetime.fromtimestamp(self.ledger.clock(), zone).date() == local_day
                    and self.ledger.operation_state(owner, operation, version, digest) == "unknown"
                    and verify(deepcopy(payload), scope, local_day, zone))

        return await self._dispatch(owner, operation, version, digest, payload, grant_current,
                                    authorize_receipt=authorize)

    async def _dispatch(self, owner, operation, version, digest, payload, authorize, *, authorize_receipt=None):
        text = self._public_text(payload)
        if text is None:
            return "unknown"
        submitted_at = None

        def check(account):
            nonlocal submitted_at
            if submitted_at is not None or account != self.account or not authorize():
                raise PermissionError("Publication dispatch context changed")
            if not self.ledger.release_manual_submission(owner, operation, version, digest, account=account):
                raise PermissionError("Publication lost its one-time submission grant")
            submitted_at = self.ledger.clock()

        try:
            dynamic_id = await self.submit_text_checked(text, check)
        except DynamicCsrfRejected as error:
            if submitted_at is None:
                return "unknown"
            settled = await asyncio.to_thread(self.ledger.settle, owner, operation,
                                              version, digest, succeeded=False, evidence=error.evidence)
            return "failed" if settled else "unknown"
        except NotSubmitted as error:
            if submitted_at is not None:
                return "unknown"
            reason = str(error)
            reason = reason if reason in {"invalid_text", "profile_of_tool", "preflight", "revoked"} else "preflight"
            settled = await asyncio.to_thread(self.ledger.record_not_submitted, owner, operation,
                                              version, digest, reason)
            return "not_submitted" if settled else "unknown"
        except (OSError, ValueError):
            return "unknown"
        if (submitted_at is None or not isinstance(dynamic_id, str)
                or not re.fullmatch(r"[1-9][0-9]{0,31}", dynamic_id)):
            return "unknown"
        if not await asyncio.to_thread(self.ledger.remember_submission, owner, operation, version, digest,
                                       native_id=dynamic_id, account=self.account, submitted_at=submitted_at):
            return "unknown"
        return await self.reconcile(owner, operation, version, digest, authorize=authorize_receipt or authorize)

    async def reconcile(self, owner, operation, version, digest, *, authorize):
        if not authorize():
            raise PermissionError("Publication receipt access revoked")
        state = await asyncio.to_thread(self.ledger.operation_state, owner, operation, version, digest)
        if state != "unknown":
            return state or "not_claimed"
        pending = await asyncio.to_thread(self.ledger.pending_submission, owner, operation, version, digest)
        if pending is None:
            return "unknown"
        payload, dynamic_id, account, submitted_at = pending
        if account != self.account:
            return "unknown"
        try:
            detail = await self.read_public_detail(dynamic_id)
            receipt = verified_text_dynamic(detail, dynamic_id=dynamic_id, account=account,
                                            body=self._public_text(payload),
                                            anonymous=isinstance(detail, dict) and
                                            detail.get("transport_authentication", "anonymous") == "anonymous",
                                            submitted_at=submitted_at, checked_at=self.ledger.clock())
        except (OSError, ValueError):
            return "unknown"
        if not authorize():
            raise PermissionError("Publication receipt access revoked")
        settled = await asyncio.to_thread(self.ledger.settle, owner, operation, version, digest,
                                          succeeded=True, evidence=receipt.evidence)
        return "succeeded" if settled else "unknown"

    def _public_text(self, payload):
        keys = set(payload) - {"account", "daily_sources"}
        if (keys == {"body", "audience", "media"}
                and payload.get("account", self.account) == self.account and payload["audience"] == "public"
                and payload["media"] == [] and isinstance(payload["body"], str) and payload["body"].strip()):
            return payload["body"]
        return None
