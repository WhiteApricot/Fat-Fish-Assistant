"""One-shot fixed BiliWhale publication bridge, for a trusted Core caller."""

import asyncio
import hashlib
import json
import logging
import math
from pathlib import Path
import re
import sqlite3

from fat_fish.communication.model import NotSubmitted
from fat_fish.external_platform.bili_write_alarms import BiliWriteAlarms, classify_platform_signal
from fat_fish.external_platform.dsh_stdio import DshProtocolError, DshStdio
from fat_fish.external_platform.publication import IMAGE_PUBLICATION_EXECUTION_SECONDS
from fat_fish.external_platform.tool_scratch import tool_scratch
from fat_fish.integrations.bilibili_read import whale_tool_environment


logger = logging.getLogger(__name__)
_UPLOAD_DIAGNOSTICS = frozenset({
    "upload_refused", "upload_invalid_data", "upload_invalid_cdn", "upload_dimensions_mismatch",
    "upload_size_zero", "upload_invalid_size",
})


def public_write_gap_seconds(profile):
    """Read the public write interval from the fixed BiliWhale profile."""
    default = 120
    if not profile:
        return default
    try:
        with (Path(profile) / "dsh" / "bili-whale.config.json").open("rb") as stream:
            raw = stream.read(65_537)
        value = None if len(raw) > 65_536 else json.loads(raw).get("risk", {}).get("writeGapSec")
        seconds = float(value or 0)
    except (AttributeError, OSError, OverflowError, TypeError, ValueError):
        return default
    return max(30, math.floor(seconds)) if math.isfinite(seconds) and seconds > 0 else default


class DynamicCsrfRejected(Exception):
    """Bilibili explicitly refused the authorized create request."""

    evidence = '{"endpoint":"dynamic_create","http":200,"code":-111}'


class WhaleTextPublisher:
    def __init__(self, tools, profile, account, *, alarm_scope=None):
        self.tools = Path(tools)
        self.profile = Path(profile)
        self.account = account
        self.alarm_scope = alarm_scope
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

    async def submit_image(self, text, content, *, width, height, authorize):
        if (not text.strip() or text.startswith("--") or len(text.encode("utf-8")) > 1500
                or not isinstance(content, bytes) or not 32 <= len(content) <= 1024 * 1024
                or not content.startswith(b"\x89PNG\r\n\x1a\n")
                or type(width) is not int or type(height) is not int or not 1 <= min(width, height)
                or max(width, height) > 1600 or content[12:16] != b"IHDR"
                or int.from_bytes(content[16:20], "big") != width
                or int.from_bytes(content[20:24], "big") != height
                or not (self.tools / "commands" / "dynamic-image.mjs").is_file()):
            raise NotSubmitted("preflight")
        params = {"body": text, "sha256": hashlib.sha256(content).hexdigest(), "width": width, "height": height}
        with tool_scratch("ffa-bili-publish-image-") as directory:
            await asyncio.to_thread((Path(directory) / "approved.png").write_bytes, content)
            return await self._request(Path(__file__).with_name("bili_dynamic_post.mjs"),
                                       "publication/submit-image", params, authorize, directory,
                                       stages=("upload", "create"), timeout=IMAGE_PUBLICATION_EXECUTION_SECONDS)

    async def submit_images(self, text, images, *, authorize):
        from fat_fish.external_platform.image_publication import MAX_PUBLICATION_IMAGES, image_description

        if (not text.strip() or text.startswith("--") or len(text.encode("utf-8")) > 1500
                or not 2 <= len(images) <= MAX_PUBLICATION_IMAGES
                or not (self.tools / "commands" / "dynamic-image.mjs").is_file()):
            raise NotSubmitted("preflight")
        assets = [image_description(content) for content in images]
        if not all(assets):
            raise NotSubmitted("preflight")
        params = {"body": text, **assets[0], "assets": assets}
        with tool_scratch("ffa-bili-publish-images-") as directory:
            for index, content in enumerate(images):
                file = "approved.png" if index == 0 else f"approved-{index + 1}.png"
                await asyncio.to_thread((Path(directory) / file).write_bytes, content)
            return await self._request(Path(__file__).with_name("bili_dynamic_post.mjs"),
                                       "publication/submit-image", params, authorize, directory,
                                       stages=("upload",) * len(images) + ("create",),
                                       timeout=IMAGE_PUBLICATION_EXECUTION_SECONDS)

    async def revise(self, payload, authorize):
        deleting = payload["kind"] == "bilibili_dynamic_delete"
        script = "dynamic.mjs" if deleting else "edit-dynamic.mjs"
        if not (self.tools / "commands" / script).is_file():
            raise NotSubmitted("preflight")
        bridge = Path(__file__).with_name("bili_dynamic_revision.mjs")
        from fat_fish.external_platform.dynamic_revision import revision_images

        params = {"target": payload["target"], "body": payload["body"],
                  "previous": payload["previous_body"], "published": payload["published_at"],
                  "original_images": revision_images(payload)}
        with tool_scratch("ffa-bili-edit-") as directory:
            method = "publication/delete" if deleting else "publication/edit"
            return await self._request(bridge, method, params, authorize, directory)

    async def _record_platform_signal(self, http, code):
        if self.alarm_scope is None or classify_platform_signal(http_status=http, platform_code=code) is None:
            return
        path, owner = self.alarm_scope

        def record():
            BiliWriteAlarms(path).record_platform_signal(owner, self.account, http_status=http, platform_code=code)

        try:
            await asyncio.to_thread(record)
        except (OSError, ValueError, sqlite3.Error):
            logger.warning("Bilibili write advisory could not be stored")

    async def _request(self, bridge, method, params, authorize, *args, stages=(None,), timeout=25):
        if not (self.profile / ".bili-ai" / "credentials.json").is_file():
            raise NotSubmitted("profile_of_tool")
        checked = 0

        async def before_post(frame):
            nonlocal checked
            if checked >= len(stages):
                raise PermissionError("Unexpected publication authorization request")
            stage = stages[checked]
            expected = {"uid": self.account}
            frame_id = "authorize"
            arguments = (self.account,)
            if stage is not None:
                expected["stage"] = stage
                frame_id += "-" + stage
                arguments += (stage,)
            if (frame.get("id") != frame_id or frame.get("method") != "publication/authorize"
                    or frame.get("params") != expected):
                raise PermissionError("Unexpected publication authorization request")
            try:
                await asyncio.to_thread(authorize, *arguments)
            except PermissionError:
                if not checked:
                    raise NotSubmitted("revoked") from None
                raise OSError("Publication interrupted after a possible upload") from None
            checked += 1
            return True

        try:
            async with DshStdio(["node", str(bridge), str(self.tools), self.account, *args],
                                 cwd=self.tools, env=whale_tool_environment(self.profile, writing=True),
                                 timeout=timeout, reverse=before_post) as transport:
                result = await transport.call(method, params)
        except (DshProtocolError, TimeoutError):
            raise OSError("Publication receipt unavailable") from None
        if isinstance(result, dict) and result.get("status") == "not_submitted" and not checked:
            reason = result.get("reason")
            raise NotSubmitted(reason if reason in ("profile_of_tool", "preflight") else "preflight")
        if checked and method in {"publication/edit", "publication/delete"}:
            action = method.rsplit("/", 1)[-1]
            receipt = result.get("platform") if isinstance(result, dict) else None
            if isinstance(receipt, dict) and type(receipt.get("http")) is int and 100 <= receipt["http"] <= 599:
                code = receipt.get("code")
                platform_code = code if type(code) is int and abs(code) <= 2**31 else None
                await self._record_platform_signal(receipt["http"], platform_code)
                logger.info("Bilibili dynamic %s response (HTTP %d, platform code %s)",
                            action, receipt["http"], platform_code if platform_code is not None else "unavailable")
            else:
                logger.info("Bilibili dynamic %s authorized without a platform HTTP receipt", action)
            return result if isinstance(result, dict) else None
        if checked and isinstance(result, dict) and result.get("status") == "unknown":
            receipt = result.get("platform")
            if isinstance(receipt, dict):
                http, code = receipt.get("http"), receipt.get("code")
                stage = stages[checked - 1] or "create"
                if (receipt.get("stage", stage) == stage and type(http) is int and 100 <= http <= 599):
                    platform_code = code if type(code) is int and abs(code) <= 2**31 else None
                    await self._record_platform_signal(http, platform_code)
                    if (stage == "create" and method in {"publication/submit", "publication/submit-image"}
                            and http == 200 and platform_code == -111):
                        raise DynamicCsrfRejected
                    reason, asset = receipt.get("reason"), receipt.get("asset")
                    code = platform_code if platform_code is not None else "unknown"
                    if (stage == "upload" and isinstance(reason, str) and reason in _UPLOAD_DIAGNOSTICS
                            and type(asset) is int and 1 <= asset <= 3 and asset == checked):
                        logger.info("Bilibili publication needs reconciliation (%s, HTTP %d, platform code %s, image %d, %s)",
                                    stage, http, code, asset, reason)
                    else:
                        logger.info("Bilibili publication needs reconciliation (%s, HTTP %d, platform code %s)",
                                    stage, http, code)
            return None
        if checked == len(stages) and isinstance(result, dict):
            return result
        return None
