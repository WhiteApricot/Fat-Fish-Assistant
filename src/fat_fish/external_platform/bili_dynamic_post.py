"""One-shot fixed BiliWhale publication bridge, for a trusted Core caller."""

import asyncio
from pathlib import Path
import re

from fat_fish.communication.model import NotSubmitted
from fat_fish.external_platform.dsh_stdio import DshProtocolError, DshStdio
from fat_fish.integrations.bilibili_read import whale_tool_environment


class WhaleTextPublisher:
    def __init__(self, tools, profile, account):
        self.tools = Path(tools)
        self.profile = Path(profile)
        self.account = account
        if (not self.tools.is_absolute() or not self.profile.is_absolute()
                or not re.fullmatch(r"[1-9][0-9]{0,23}", account or "")
                or not (self.tools / "commands" / "dynamic.mjs").is_file()):
            raise ValueError("Fixed publication tool and independent profile required")

    async def submit(self, text, authorize):
        if not text.strip() or text.startswith("--") or len(text.encode("utf-8")) > 1500:
            raise NotSubmitted("invalid_text")
        bridge = Path(__file__).with_name("bili_dynamic_post.mjs")
        result = await self._request(bridge, "publication/submit", {"body": text}, authorize)
        return result.get("id") if result is not None else None

    async def revise(self, payload, authorize):
        from fat_fish.external_platform.tool_scratch import tool_scratch

        deleting = payload["kind"] == "bilibili_dynamic_delete"
        script = "dynamic.mjs" if deleting else "edit-dynamic.mjs"
        if not (self.tools / "commands" / script).is_file():
            raise NotSubmitted("preflight")
        bridge = Path(__file__).with_name("bili_dynamic_revision.mjs")
        params = {"target": payload["target"], "body": payload["body"],
                  "previous": payload["previous_body"], "published": payload["published_at"]}
        with tool_scratch("ffa-bili-edit-") as directory:
            method = "publication/delete" if deleting else "publication/edit"
            await self._request(bridge, method, params, authorize, directory)

    async def _request(self, bridge, method, params, authorize, *args):
        if not (self.profile / ".bili-ai" / "credentials.json").is_file():
            raise NotSubmitted("profile_of_tool")
        checked = False

        async def before_post(frame):
            nonlocal checked
            if (checked or frame.get("id") != "authorize" or frame.get("method") != "publication/authorize"
                    or frame.get("params") != {"uid": self.account}):
                raise PermissionError("Unexpected publication authorization request")
            try:
                await asyncio.to_thread(authorize, self.account)
            except PermissionError:
                raise NotSubmitted("revoked") from None
            checked = True
            return True

        try:
            async with DshStdio(["node", str(bridge), str(self.tools), self.account, *args],
                                 cwd=self.tools, env=whale_tool_environment(self.profile, writing=True),
                                 timeout=25, reverse=before_post) as transport:
                result = await transport.call(method, params)
        except DshProtocolError:
            raise OSError("Publication receipt unavailable") from None
        if isinstance(result, dict) and result.get("status") == "not_submitted" and not checked:
            reason = result.get("reason")
            raise NotSubmitted(reason if reason in ("profile_of_tool", "preflight") else "preflight")
        return result if checked and isinstance(result, dict) else None
