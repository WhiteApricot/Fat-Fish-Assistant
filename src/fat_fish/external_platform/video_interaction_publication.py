"""Dispatch an authorized video like or private favorite and verify remote state."""

import asyncio
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess

from fat_fish.communication.model import NotSubmitted
from fat_fish.external_platform.bili_comment_post import CommentIntent
from fat_fish.external_platform.bili_dynamic_detail import WhalePublicDynamicReader
from fat_fish.external_platform.bili_favorite_state import read_favorite_state
from fat_fish.external_platform.dsh_stdio import DshProtocolError, DshStdio
from fat_fish.integrations.bilibili_read import (
    _finish_blocking_read, _run_read_process, dynamic_evidence, resolve, whale_tool_environment,
)
from fat_fish.memory.experience import sensitive_information


@dataclass(frozen=True)
class VideoLikeIntent:
    target: str
    aid: str

    def __post_init__(self):
        ref = resolve(self.target) if isinstance(self.target, str) else None
        if (ref is None or ref.kind != "video" or not ref.native_id.startswith("BV") or ref.url != self.target
                or not CommentIntent._id(self.aid)):
            raise ValueError("Unverified video target")

    @property
    def native_id(self):
        return self.aid


def public_dynamic_fingerprint(evidence):
    metadata = evidence.get("metadata", {})
    text = evidence.get("text")
    author = metadata.get("author_id")
    if (evidence.get("status") != "complete" or evidence.get("authentication") != "anonymous"
            or not isinstance(text, str) or not text.strip() or not CommentIntent._id(author)):
        return None
    canonical = json.dumps([author, text], ensure_ascii=False, separators=(",", ":"))
    return sha256(canonical.encode()).hexdigest()


@dataclass(frozen=True)
class DynamicLikeIntent:
    target: str
    dynamic_id: str
    evidence_digest: str | None = None

    def __post_init__(self):
        reference = resolve(self.target) if isinstance(self.target, str) else None
        if (reference is None or reference.kind != "dynamic" or reference.url != self.target
                or reference.native_id != self.dynamic_id or not CommentIntent._id(self.dynamic_id)
                or (self.evidence_digest is not None and not re.fullmatch(r"[0-9a-f]{64}", self.evidence_digest))):
            raise ValueError("Unverified dynamic target")

    @property
    def native_id(self):
        return self.dynamic_id


@dataclass(frozen=True)
class FavoriteIntent(VideoLikeIntent):
    folder: str
    reason: str

    def __post_init__(self):
        super().__post_init__()
        if (not CommentIntent._id(self.folder)
                or not isinstance(self.reason, str) or not 6 <= len(self.reason.strip()) <= 120
                or self.reason != self.reason.strip() or self.reason.startswith("--")
                or sensitive_information(self.reason) or re.search(r"[\x00-\x1f\x7f]", self.reason)):
            raise ValueError("Unverified favorite target or reason")


class WhaleVideoInteractionPublisher:
    def __init__(self, cli, profile, account):
        self.cli, self.profile, self.account = Path(cli), Path(profile), account
        if (not self.cli.is_absolute() or self.cli.name != "bili.mjs" or not self.cli.is_file()
                or not self.profile.is_absolute() or not CommentIntent._id(account)):
            raise ValueError("Pinned video interaction tools and isolated account required")

    async def _submit(self, script, options, protocol, scope, payload, check):
        sent = False
        args = ["node", str(Path(__file__).with_name(script)), str(self.cli.parent), *options]

        async def before_post(frame):
            nonlocal sent
            if (sent or frame.get("method") != f"{protocol}/authorize" or frame.get("id") != "authorize"
                    or frame.get("params") != scope):
                raise PermissionError("Unexpected interaction authorization")
            try:
                await asyncio.to_thread(check)
            except PermissionError:
                raise NotSubmitted("revoked") from None
            sent = True
            return True

        try:
            async with DshStdio(args, cwd=self.cli.parent, env=whale_tool_environment(self.profile, writing=True),
                                 timeout=25, reverse=before_post) as context:
                result = await context.call(f"{protocol}/add", payload)
        except DshProtocolError:
            raise OSError("Video interaction returned no status") from None
        status = result.get("status") if isinstance(result, dict) else None
        if not sent and status in {"already_present", "not_submitted"}:
            return status
        return "submitted" if sent and status == "accepted" else "unknown"

class WhaleFavoritePublisher(WhaleVideoInteractionPublisher):
    async def add(self, intent, check):
        options = [self.account, intent.folder, resolve(intent.target).native_id, intent.aid]
        scope = {"bot": self.account, "folder": intent.folder, "aid": intent.aid}
        return await self._submit("bili_favorite_post.mjs", options, "favorite", scope, {"reason": intent.reason}, check)

    async def membership(self, intent):
        return await read_favorite_state(intent.target, aid=intent.aid, folder=intent.folder)


class WhaleLikePublisher(WhaleVideoInteractionPublisher):
    async def _add_like(self, intent, check):
        options, scope, _ = self._invocation(intent, "add")
        return await self._submit(self.script, options, "like", scope, {}, check)

    async def membership(self, intent):
        def read():
            options, _, expected = self._invocation(intent, "read")
            args = ["node", str(Path(__file__).with_name(self.script)), str(self.cli.parent), *options]
            result = _run_read_process(args, cwd=self.cli.parent, env=whale_tool_environment(self.profile))
            if result.returncode or not 0 < len(result.stdout) <= 1024:
                raise OSError("Like receipt unavailable")
            proof = json.loads(result.stdout)
            if (not isinstance(proof, dict) or any(proof.get(name) != value for name, value in expected.items())
                    or type(proof.get("present")) is not bool):
                raise ValueError("Like receipt scope changed")
            return {"status": "present" if proof["present"] else self.negative_status, "target": intent.target}

        try:
            return await _finish_blocking_read(read)
        except subprocess.TimeoutExpired:
            raise OSError("Like receipt timed out") from None


class WhaleVideoLikePublisher(WhaleLikePublisher):
    script = "bili_video_like.mjs"
    negative_status = "unconfirmed"

    def _invocation(self, intent, mode):
        bvid = resolve(intent.target).native_id
        scope = {"bot": self.account, "aid": intent.aid}
        return [self.account, bvid, intent.aid, mode], scope, {**scope, "bvid": bvid}

    async def add(self, intent, check):
        return await self._add_like(intent, check)


class WhaleDynamicLikePublisher(WhaleLikePublisher):
    script = "bili_dynamic_like.mjs"
    negative_status = "absent"

    def _invocation(self, intent, mode):
        scope = {"bot": self.account, "dynamic_id": intent.dynamic_id}
        return [self.account, intent.dynamic_id, mode], scope, scope

    async def add(self, intent, check):
        try:
            reader = WhalePublicDynamicReader(self.cli.parent)
            detail = await reader.read(intent.dynamic_id)
            public = dynamic_evidence(resolve(intent.target), detail)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            raise NotSubmitted("preflight") from None
        metadata = public.get("metadata", {})
        if (public.get("status") not in {"partial", "complete"} or public.get("authentication") != "anonymous"
                or not metadata.get("type") or not CommentIntent._id(metadata.get("author_id"))
                or (intent.evidence_digest is not None and public_dynamic_fingerprint(public) != intent.evidence_digest)):
            raise NotSubmitted("preflight")
        return await self._add_like(intent, check)


class VideoInteractionPublication:
    def __init__(self, ledger, publisher, kind):
        self.ledger, self.publisher, self.kind = ledger, publisher, kind
        self.intent_type = {"bilibili_favorite": FavoriteIntent, "bilibili_video_like": VideoLikeIntent,
                            "bilibili_dynamic_like": DynamicLikeIntent}[kind]

    async def add(self, owner, operation, intent, *, authorize):
        if type(intent) is not self.intent_type:
            raise ValueError("Invalid video interaction intent")
        payload = {"kind": self.kind, "account": self.publisher.account, **asdict(intent)}
        claim = await asyncio.to_thread(self.ledger.claim_video_interaction, owner, operation, payload, authorize=authorize)
        if claim is None:
            return {"status": "not_claimed"}
        version, digest = claim
        result = {"operation": operation, "version": version, "fingerprint": digest}
        attempted = False

        def check():
            nonlocal attempted
            if (attempted or not authorize() or not self.ledger.remember_submission(
                    owner, operation, version, digest, native_id=intent.native_id, account=self.publisher.account,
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
                status = await self.reconcile(owner, operation, version, digest, folder=payload.get("folder"), authorize=authorize)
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
            if (pending and pending[0].get("kind") == self.kind
                    and pending[0].get("folder") == folder and pending[2] == self.publisher.account):
                return "succeeded"
            closed = await asyncio.to_thread(self.ledger.close_abandoned_video_interaction, owner, operation, version,
                                             digest, kind=self.kind, account=self.publisher.account, folder=folder,
                                             authorize=authorize)
            return "not_submitted" if closed else "unknown"
        payload, native_id, account, _ = pending
        if (payload.get("kind") != self.kind or payload.get("account") != account
                or account != self.publisher.account or payload.get("folder") != folder):
            return "unknown"
        intent = self.intent_type(**{name: value for name, value in payload.items() if name not in {"kind", "account"}})
        if intent.native_id != native_id:
            return "unknown"
        try:
            receipt = await self.publisher.membership(intent)
        except (OSError, ValueError):
            return "unknown"
        if (receipt.get("status") != "present" or receipt.get("folder") != folder
                or receipt.get("target") != intent.target or not await asyncio.to_thread(authorize)):
            return "unknown"
        evidence = json.dumps({"target": intent.target, "folder": folder, "present": True},
                              separators=(",", ":"))
        settled = await asyncio.to_thread(self.ledger.settle, owner, operation, version, digest,
                                          succeeded=True, evidence=evidence)
        return "succeeded" if settled else "unknown"
