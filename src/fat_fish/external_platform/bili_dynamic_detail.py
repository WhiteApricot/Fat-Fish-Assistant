"""Read the pinned BiliWhale dynamic detail without platform credentials."""

from functools import partial
import json
from pathlib import Path
import re
import os

from fat_fish.integrations.bilibili_read import (
    _finish_blocking_read, _run_read_process, dynamic_evidence, public_dynamic_access, read_public_opus_detail, resolve,
    whale_public_tool_environment, whale_tool_environment,
)

from fat_fish.external_platform.tool_scratch import tool_scratch


class WhalePublicDynamicReader:
    def __init__(self, tools):
        self.tools = Path(tools)
        if not self.tools.is_absolute() or not (self.tools / "verify" / "dynamic-inspect.mjs").is_file():
            raise ValueError("Fixed BiliWhale inspection tool required")

    async def read_authenticated(self, dynamic_id, *, profile, account):
        home = Path(profile)
        if (not home.is_absolute() or not (home / ".bili-ai" / "credentials.json").is_file()
                or not isinstance(account, str) or not re.fullmatch(r"[1-9][0-9]{0,23}", account)):
            raise ValueError("Independent Bot authentication required")
        if not isinstance(dynamic_id, str) or not re.fullmatch(r"[1-9][0-9]{0,23}", dynamic_id):
            raise ValueError("Invalid Bilibili dynamic ID")
        return await _finish_blocking_read(self._run, dynamic_id, home, whale_tool_environment(home), account)

    async def read_image(self, url):
        import aiohttp

        from fat_fish.external_platform.image_publication import normalize_image, public_image_url
        from fat_fish.integrations.text_files import fetch_bytes

        if not public_image_url(url):
            raise ValueError("Unverified dynamic image source")
        try:
            raw = await fetch_bytes(url, 3 * 1024 * 1024, allow_url=lambda value: value == url)
        except aiohttp.ClientError as error:
            raise OSError("Public dynamic image unavailable") from error
        return await _finish_blocking_read(normalize_image, raw)

    async def read(self, dynamic_id):
        if not isinstance(dynamic_id, str) or not re.fullmatch(r"[1-9][0-9]{0,23}", dynamic_id):
            raise ValueError("Invalid Bilibili dynamic ID")
        from .bili_read_access import read_access

        if await _finish_blocking_read(read_access) == "anonymous":
            return await _finish_blocking_read(self._read_public_receipt, dynamic_id)
        detail = await self.read_authenticated(dynamic_id, profile=os.environ["FFA_BILI_WHALE_PROFILE_DIR"],
                                               account=os.environ["FFA_BILI_BOT_UID"])
        data = detail.get("data")
        item = data.get("item") if isinstance(data, dict) else None
        if not public_dynamic_access(item) or item.get("id_str") != dynamic_id or detail.get("code") != 0:
            raise ValueError("Cannot verify public dynamic visibility")
        return {**detail, "transport_authentication": "verified_bot", "visibility": "public"}

    def _page(self, detail, reference, receipt_images=False):
        if detail.get("transport_authentication") != "verified_bot":
            return read_public_opus_detail(reference, True, receipt_images=receipt_images)
        from fat_fish.integrations.bilibili_read import _public_opus_detail, _session_html

        page = _public_opus_detail(reference, _session_html(reference).decode("utf-8", "strict"),
                                   receipt_links=True, receipt_images=receipt_images)
        if page is not None:
            page.update(transport_authentication="verified_bot", visibility=detail["visibility"])
        return page

    async def read_image_detail(self, dynamic_id):
        """Read exact text and image positions when API detail omits the text."""
        from fat_fish.external_platform.image_publication import public_image_snapshot

        detail = await self.read(dynamic_id)
        reference = resolve(f"https://www.bilibili.com/opus/{dynamic_id}")
        current = dynamic_evidence(reference, detail)
        metadata = current.get("metadata", {})
        author, published = metadata.get("author_id"), metadata.get("published_at")
        image_count = current.get("images_seen")
        if (current.get("status") != "partial" or current.get("body_available")
                or metadata.get("type") != "DYNAMIC_TYPE_DRAW" or not author or not published
                or type(image_count) is not int or image_count < 1):
            return detail
        item = detail["data"]["item"]
        if item.get("orig") is not None or item["modules"]["module_dynamic"].get("additional") is not None:
            return detail
        page = await _finish_blocking_read(partial(self._page, detail, reference, receipt_images=True))
        snapshot = public_image_snapshot(page, dynamic_id=dynamic_id, account=author)
        if snapshot is None or snapshot[1] != published or len(snapshot[2]) != image_count:
            return detail
        return page

    async def read_text_detail(self, dynamic_id):
        """Supplement a matching but incomplete public text detail with its public page."""
        detail = await self.read(dynamic_id)
        reference = resolve(f"https://www.bilibili.com/opus/{dynamic_id}")
        if reference is None:
            return detail
        current = dynamic_evidence(reference, detail)
        metadata = current.get("metadata", {})
        if current["status"] != "partial" or current["body_available"]:
            return detail
        item = detail["data"]["item"]
        modules = item.get("modules")
        dynamic = modules.get("module_dynamic") if isinstance(modules, dict) else None
        dynamic = dynamic if isinstance(dynamic, dict) else {}
        if item.get("orig") is not None or dynamic.get("additional") is not None:
            return detail
        major = dynamic.get("major")
        if metadata.get("type") == "DYNAMIC_TYPE_DRAW":
            # The create endpoint also uses an empty draw wrapper for plain text.
            draw = major.get("draw") if isinstance(major, dict) else None
            if (not isinstance(draw, dict) or draw.get("items") != [] or major.get("type") != "MAJOR_TYPE_DRAW"
                    or set(draw) - {"id", "items"} or any(value is not None for key, value in major.items()
                                                         if key not in {"type", "draw"})):
                return detail
        elif metadata.get("type") != "DYNAMIC_TYPE_WORD" or major is not None:
            return detail
        candidate = await _finish_blocking_read(self._page, detail, reference)
        if candidate is None:
            return detail
        page = dynamic_evidence(reference, candidate)
        observed = page.get("metadata", {})
        if (page["status"] != "complete" or any(
                metadata.get(key) is not None and metadata[key] != observed.get(key)
                for key in ("author_id", "published_at"))):
            return detail
        return candidate

    def _read_public_receipt(self, dynamic_id):
        with tool_scratch("ffa-bili-public-detail-") as public:
            return self._run(dynamic_id, Path(public), whale_public_tool_environment(public))

    def _run(self, dynamic_id, cwd, env, *args):
        bridge = Path(__file__).with_name("bili_dynamic_detail.mjs")
        result = _run_read_process(["node", str(bridge), str(self.tools), dynamic_id, *args], cwd=cwd, env=env)
        if result.returncode or not 0 < len(result.stdout) <= 1_000_000:
            raise OSError("Bilibili dynamic detail unavailable")
        payload = json.loads(result.stdout)
        if not isinstance(payload, dict):
            raise ValueError("Invalid dynamic detail response")
        return payload
