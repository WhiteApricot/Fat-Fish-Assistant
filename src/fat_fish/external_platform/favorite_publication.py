"""Apply an explicitly authorized addition to a single private Bot favorites folder."""

import asyncio
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re

from fat_fish.communication.model import NotSubmitted
from fat_fish.external_platform.bili_comment_post import CommentIntent
from fat_fish.external_platform.bili_favorite_state import read_favorite_state
from fat_fish.external_platform.dsh_stdio import DshProtocolError, DshStdio
from fat_fish.integrations.bilibili_read import resolve, whale_tool_environment
from fat_fish.memory.experience import sensitive_information


@dataclass(frozen=True)
class FavoriteIntent:
    target: str
    aid: str
    folder: str
    reason: str

    def __post_init__(self):
        ref = resolve(self.target) if isinstance(self.target, str) else None
        if (ref is None or ref.kind != "video" or not ref.native_id.startswith("BV") or ref.url != self.target
                or not CommentIntent._id(self.aid) or not CommentIntent._id(self.folder)
                or not isinstance(self.reason, str) or not 6 <= len(self.reason.strip()) <= 120
                or self.reason != self.reason.strip() or self.reason.startswith("--")
                or sensitive_information(self.reason) or re.search(r"[\x00-\x1f\x7f]", self.reason)):
            raise ValueError("Unverified favorite target or reason")


class WhaleFavoritePublisher:
    def __init__(self, cli, profile, account):
        self.cli, self.profile, self.account = Path(cli), Path(profile), account
        if (not self.cli.is_absolute() or self.cli.name != "bili.mjs" or not self.cli.is_file()
                or not self.profile.is_absolute() or not CommentIntent._id(account)):
            raise ValueError("Pinned favorite tool and isolated account required")

    async def add(self, intent, check):
        sent = False
        args = ["node", str(Path(__file__).with_name("bili_favorite_post.mjs")), str(self.cli.parent),
                self.account, intent.folder, resolve(intent.target).native_id, intent.aid]

        async def before_post(frame):
            nonlocal sent
            if (sent or frame.get("method") != "favorite/authorize" or frame.get("id") != "authorize"
                    or frame.get("params") != {"bot": self.account, "folder": intent.folder, "aid": intent.aid}):
                raise PermissionError("Unexpected favorite authorization")
            try:
                await asyncio.to_thread(check)
            except PermissionError:
                raise NotSubmitted("revoked") from None
            sent = True
            return True

        try:
            async with DshStdio(args, cwd=self.cli.parent, env=whale_tool_environment(self.profile, writing=True),
                                 timeout=25, reverse=before_post) as context:
                result = await context.call("favorite/add", {"reason": intent.reason})
        except DshProtocolError:
            raise OSError("Favorite submission returned no status") from None
        status = result.get("status") if isinstance(result, dict) else None
        if not sent and status in {"already_present", "not_submitted"}:
            return status
        return "submitted" if sent and status == "accepted" else "unknown"

    async def membership(self, intent):
        return await read_favorite_state(intent.target, aid=intent.aid, folder=intent.folder)


class FavoritePublication:
    def __init__(self, ledger, publisher):
        self.ledger, self.publisher = ledger, publisher

    async def add(self, owner, operation, intent, *, authorize):
        payload = {"kind": "bilibili_favorite", "account": self.publisher.account, **asdict(intent)}
        claim = await asyncio.to_thread(self.ledger.claim_favorite, owner, operation, payload, authorize=authorize)
        if claim is None:
            return {"status": "not_claimed"}
        version, digest = claim
        result = {"operation": operation, "version": version, "fingerprint": digest}
        attempted = False

        def check():
            nonlocal attempted
            if (attempted or not authorize() or not self.ledger.remember_submission(
                    owner, operation, version, digest, native_id=intent.aid, account=self.publisher.account,
                    submitted_at=self.ledger.clock())):
                raise PermissionError("Favorite authorization or reservation changed")
            attempted = True

        try:
            status = await self.publisher.add(intent, check)
        except NotSubmitted:
            status = "not_submitted"
        except (OSError, ValueError):
            status = "unknown"
        if attempted:
            try:
                status = await self.reconcile(owner, operation, version, digest, folder=intent.folder, authorize=authorize)
            except PermissionError:
                status = "unknown"
        elif status in {"already_present", "not_submitted"}:
            saved = await asyncio.to_thread(self.ledger.record_not_submitted, owner, operation, version, digest, "preflight")
            if not saved:
                status = "unknown"
        else:
            status = "unknown"
        return {"status": status, **result}

    async def reconcile(self, owner, operation, version, digest, *, folder, authorize):
        if not await asyncio.to_thread(authorize):
            raise PermissionError("Favorite receipt access revoked")
        pending = await asyncio.to_thread(self.ledger.pending_submission, owner, operation, version, digest)
        if pending is None:
            pending = await asyncio.to_thread(self.ledger.verified_submission, owner, operation, version, digest)
            if (pending and pending[0].get("kind") == "bilibili_favorite"
                    and pending[0].get("folder") == folder and pending[2] == self.publisher.account):
                return "succeeded"
            closed = await asyncio.to_thread(self.ledger.close_abandoned_favorite, owner, operation, version, digest,
                                             account=self.publisher.account, folder=folder, authorize=authorize)
            return "not_submitted" if closed else "unknown"
        payload, aid, account, _ = pending
        if (payload.get("kind") != "bilibili_favorite" or payload.get("account") != account
                or account != self.publisher.account or payload.get("aid") != aid or payload.get("folder") != folder):
            return "unknown"
        intent = FavoriteIntent(payload["target"], aid, payload["folder"], payload["reason"])
        try:
            receipt = await self.publisher.membership(intent)
        except (OSError, ValueError):
            return "unknown"
        if (receipt.get("status") != "present" or receipt.get("folder") != folder
                or receipt.get("target") != intent.target or not await asyncio.to_thread(authorize)):
            return "unknown"
        evidence = json.dumps({"target": intent.target, "folder": intent.folder, "present": True},
                              separators=(",", ":"))
        settled = await asyncio.to_thread(self.ledger.settle, owner, operation, version, digest,
                                          succeeded=True, evidence=evidence)
        return "succeeded" if settled else "unknown"
