"""Transport for confirmed, recipient-bound Bilibili private replies."""

import asyncio
import json
import logging
import math
import os
from pathlib import Path
import re

from fat_fish.communication.model import NotSubmitted
from fat_fish.external_platform.dsh_stdio import DshProtocolError, DshStdio
from fat_fish.integrations.bilibili_read import whale_tool_environment

_UID = re.compile(r"[1-9][0-9]{0,23}")
_PINNED_DEFAULT_DM_GAP_SECONDS = 60
logger = logging.getLogger(__name__)


def _reply_gap_seconds(profile):
    # Match the pinned traffic.mjs configuration path and default for the independent profile.
    try:
        raw = json.loads((profile / "dsh" / "bili-whale.config.json").read_text(encoding="utf-8"))
        value = raw.get("risk", {}).get("dmGapSec", _PINNED_DEFAULT_DM_GAP_SECONDS)
        seconds = float(value or 0)  # The fixed tool's Number() treats null and empty strings as zero.
    except (AttributeError, OSError, TypeError, ValueError, OverflowError):
        return _PINNED_DEFAULT_DM_GAP_SECONDS
    return max(0, math.floor(seconds)) if math.isfinite(seconds) else _PINNED_DEFAULT_DM_GAP_SECONDS


def whale_private_send_delay(now, profile=None):
    """Read the pinned tool's shared write spacing before reserving a recommendation."""
    profile = profile if profile is not None else os.getenv("FFA_BILI_WHALE_PROFILE_DIR")
    if not profile:
        return 0
    directory = Path(profile)
    if not directory.is_absolute():
        raise ValueError("Bilibili tool profile must be absolute")
    try:
        with (directory / ".bili-ai" / "traffic-state.json").open("rb") as file:
            raw = file.read(2_000_001)
    except FileNotFoundError:
        return 0
    if len(raw) > 2_000_000:
        raise ValueError("Bilibili traffic history exceeds read limit")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("Invalid Bilibili traffic history")
    accounts = data.get("accounts", {})
    if not isinstance(accounts, dict) or not all(isinstance(row, dict) for row in accounts.values()):
        raise ValueError("Invalid Bilibili traffic accounts")

    def seconds(value):
        if type(value) not in (int, float) or not 0 <= value <= 2**53 or not math.isfinite(value):
            raise ValueError("Invalid Bilibili traffic timestamp")
        return value / 1000

    last_write = max((seconds(row.get("lastWrite", 0)) for row in accounts.values()), default=0)
    gap_ready = last_write + _reply_gap_seconds(directory) if last_write else 0
    return max(0, gap_ready - now, seconds(data.get("until", 0)) - now)


class WhalePrivatePublisher:
    def __init__(self, *, tools, profile, bot):
        self.tools = Path(tools)
        self.profile = Path(profile)
        self.bot = bot
        if (not self.tools.is_absolute() or not self.profile.is_absolute()
                or not _UID.fullmatch(bot) or not (self.tools / "commands" / "dm.mjs").is_file()):
            raise ValueError("Fixed BiliWhale DM tools and an independent account required")

    def reply_gap_seconds(self):
        return _reply_gap_seconds(self.profile)

    async def wait_for_reply_gap(self, previous_receipt_at, allowed, *, clock):
        if previous_receipt_at is None:
            return
        ready = previous_receipt_at + await asyncio.to_thread(self.reply_gap_seconds)
        while (remaining := ready - clock()) > 0:
            if remaining >= 1800 or not await asyncio.to_thread(allowed):
                raise NotSubmitted("Bilibili task reply cannot wait within its delivery window")
            await asyncio.sleep(min(remaining, 30))
        if not await asyncio.to_thread(allowed):
            raise NotSubmitted("Bilibili task reply authorization or deadline changed")

    async def reply(self, peer, body, allowed):
        if (not isinstance(peer, str) or not _UID.fullmatch(peer) or peer == self.bot
                or not isinstance(body, str) or not body.strip() or len(body.encode()) > 1200
                or len(body.encode("utf-16-le")) > 600):
            raise NotSubmitted("Invalid DM reply")
        if not (self.profile / ".bili-ai" / "credentials.json").is_file():
            raise NotSubmitted("DM tool profile unavailable")
        authorized = False

        async def authorize(frame):
            nonlocal authorized
            if (authorized or frame.get("method") != "dm/authorize" or frame.get("id") != "authorize"
                    or frame.get("params") != {"bot": self.bot, "peer": peer}):
                raise PermissionError("Mismatched DM authorization")
            if not await allowed():
                raise NotSubmitted("DM permission revoked")
            authorized = True
            return True

        bridge = Path(__file__).with_name("bili_dm_reply.mjs")
        try:
            async with DshStdio(["node", str(bridge), str(self.tools), self.bot, peer],
                                 cwd=self.tools, env=whale_tool_environment(self.profile, writing=True),
                                 timeout=20, reverse=authorize) as transport:
                result = await transport.call("dm/reply", {"body": body})
        except DshProtocolError:
            raise OSError("Bilibili DM receipt unavailable") from None
        if not authorized and isinstance(result, dict) and result.get("status") == "not_submitted":
            raise NotSubmitted("Bilibili DM preflight failed")
        if (not authorized or not isinstance(result, dict) or not _UID.fullmatch(str(result.get("id", "")))
                or type(result.get("timestamp")) is not int or result["timestamp"] <= 0):
            if authorized and isinstance(result, dict):
                http, code = result.get("http_status"), result.get("remote_code")
                logger.warning("Bilibili DM unverified response (http=%s, code=%s)",
                               http if type(http) is int and 100 <= http <= 599 else "unknown",
                               code if type(code) is int and abs(code) <= 2**31 else "unknown")
            raise OSError("Bilibili DM receipt uncertain")
        return result["id"], result["timestamp"]
