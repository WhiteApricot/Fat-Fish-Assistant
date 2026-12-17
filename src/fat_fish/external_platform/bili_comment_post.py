"""Dispatch one exact comment through the pinned BiliWhale command."""

import asyncio
from dataclasses import dataclass, replace
import json
from pathlib import Path
import re

from fat_fish.communication.model import NotSubmitted
from fat_fish.external_platform.dsh_stdio import DshProtocolError, DshStdio
from fat_fish.integrations.bilibili_read import (
    _finish_blocking_read, _run_read_process, resolve, video_read_environment, whale_tool_environment,
)

_ID = re.compile(r"[1-9][0-9]{0,23}")


@dataclass(frozen=True)
class CommentIntent:
    target: str
    oid: str
    comment_type: int
    body: str
    root: str | None = None
    parent: str | None = None

    def __post_init__(self):
        reference = resolve(self.target) if isinstance(self.target, str) else None
        kinds = {1: "video", 11: "dynamic", 17: "dynamic"}
        if (reference is None or reference.url != self.target
                or type(self.comment_type) is not int or kinds.get(self.comment_type) != reference.kind
                or (reference.kind == "video" and not reference.native_id.startswith("BV"))
                or not self._id(self.oid) or (self.root is None) != (self.parent is None)
                or (self.root is not None and not all(map(self._id, (self.root, self.parent))))
                or not isinstance(self.body, str) or not self.body.strip() or self.body.startswith("--")
                or len(self.body.encode()) > 1000):
            raise ValueError("Invalid comment intent")

    @staticmethod
    def _id(value):
        return isinstance(value, str) and _ID.fullmatch(value) is not None


def public_comment_point(row, intent, reply, root):
    return (isinstance(row, dict) and row.get("oid") == intent.oid and type(row.get("type")) is int
            and row["type"] == intent.comment_type and row.get("reply") == reply and row.get("root") == root
            and type(row.get("visibility")) is int and row["visibility"] == 0
            and CommentIntent._id(row.get("author"))
            and (row.get("parent") == "0" if root == "0" else CommentIntent._id(row.get("parent"))))


class WhaleCommentPublisher:
    def __init__(self, tools, profile, account):
        self.tools = Path(tools)
        self.profile = Path(profile)
        self.account = account
        if (not self.tools.is_absolute() or not self.profile.is_absolute()
                or not CommentIntent._id(account) or not (self.tools / "commands" / "comment.mjs").is_file()):
            raise ValueError("Fixed comment command and independent Bot profile required")

    async def submit(self, intent: CommentIntent, authorize):
        if not isinstance(intent, CommentIntent):
            raise ValueError("Comment intent required")
        if not (self.profile / ".bili-ai" / "credentials.json").is_file():
            raise NotSubmitted("profile_of_tool")
        if intent.parent is not None:
            await self._require_public_parent(intent)
        bridge = Path(__file__).with_name("bili_comment_post.mjs")
        params = {"target": intent.target, "oid": intent.oid, "type": intent.comment_type,
                  "body": intent.body, "root": intent.root, "parent": intent.parent}
        checked = False

        async def before_post(frame):
            nonlocal checked
            if (checked or frame.get("method") != "comment/authorize" or frame.get("id") != "authorize"
                    or frame.get("params") != {"uid": self.account}):
                raise PermissionError("Unexpected comment authorization request")
            try:
                await asyncio.to_thread(authorize, self.account)
            except PermissionError:
                raise NotSubmitted("revoked") from None
            checked = True
            return True

        try:
            async with DshStdio(["node", str(bridge), str(self.tools), self.account],
                                 cwd=self.tools, env=whale_tool_environment(self.profile, writing=True),
                                 timeout=35, reverse=before_post) as transport:
                result = await transport.call("comment/submit", params)
        except DshProtocolError:
            raise OSError("Comment receipt unavailable") from None
        if not isinstance(result, dict):
            return None
        if not checked and result.get("status") == "not_submitted":
            reason = result.get("reason")
            raise NotSubmitted(reason if reason in {"preflight", "profile_of_tool"} else "preflight")
        reply = result.get("id")
        return reply if checked and CommentIntent._id(reply) else None

    async def _require_public_parent(self, intent):
        # The receipt bridge queries roots and nested replies through different routes.
        top_level = intent.root == intent.parent
        lookup = replace(intent, root=None, parent=None) if top_level else intent
        try:
            row = await self.read_public(lookup, intent.parent)
        except (OSError, ValueError):
            raise NotSubmitted("preflight") from None
        if not public_comment_point(row, intent, intent.parent, "0" if top_level else intent.root):
            raise NotSubmitted("preflight")

    async def mention_name(self, peer):
        if not CommentIntent._id(peer) or peer == self.account:
            raise ValueError("Invalid bound mention recipient")
        bridge = Path(__file__).with_name("bili_mention_name.mjs")

        def read():
            result = _run_read_process(["node", str(bridge), str(self.tools), self.account, peer],
                                       cwd=self.tools, env=whale_tool_environment(self.profile))
            if result.returncode or not 0 < len(result.stdout) <= 1024:
                raise OSError("Bilibili profile unavailable")
            profile = json.loads(result.stdout)
            name = profile.get("name")
            if (profile.get("mid") != peer or not isinstance(name, str)
                    or not 0 < len(name) <= 32 or "@" in name
                    or any(char.isspace() or not char.isprintable() for char in name)):
                raise ValueError("Unverified mention name")
            return name

        return await _finish_blocking_read(read)

    async def read_public(self, intent: CommentIntent, reply: str):
        """Look up a public comment using the same verified Bot as the posting route."""
        from fat_fish.external_platform.tool_scratch import tool_scratch
        if not isinstance(intent, CommentIntent) or not CommentIntent._id(reply):
            raise ValueError("Invalid comment receipt coordinates")
        bridge = Path(__file__).with_name("bili_comment_receipt.mjs")

        def read():
            with tool_scratch("ffa-bili-comment-receipt-") as home:
                env = video_read_environment(home)
                if "FFA_VIDEO_READER_UID" in env and env["FFA_VIDEO_READER_UID"] != self.account:
                    raise ValueError("Comment reader account mismatch")
                result = _run_read_process(
                    ["node", str(bridge), str(self.tools), intent.target, intent.oid,
                     str(intent.comment_type), reply, intent.root or ""],
                    cwd=home, env=env,
                )
            if result.returncode or not 0 < len(result.stdout) < 16384:
                raise OSError("Public comment receipt unavailable")
            return json.loads(result.stdout)

        return await _finish_blocking_read(read)
