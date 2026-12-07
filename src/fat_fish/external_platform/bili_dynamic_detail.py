"""Read the pinned BiliWhale dynamic detail without platform credentials."""

import json
from pathlib import Path
import re

from fat_fish.integrations.bilibili_read import (
    _finish_blocking_read, _run_read_process, whale_public_tool_environment, whale_tool_environment,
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
        return await _finish_blocking_read(self._read, dynamic_id)

    def _read(self, dynamic_id):
        with tool_scratch("ffa-bili-public-detail-") as public:
            return self._run(dynamic_id, Path(public), whale_public_tool_environment(public))

    def _run(self, dynamic_id, cwd, env, *args):
        bridge = Path(__file__).with_name("bili_dynamic_detail.mjs")
        result = _run_read_process(["node", str(bridge), str(self.tools), dynamic_id, *args], cwd=cwd, env=env)
        if result.returncode or not 0 < len(result.stdout) <= 1_000_000:
            raise OSError("Bilibili dynamic detail unavailable")
        payload = json.loads(result.stdout)
        if not isinstance(payload, dict):
            raise ValueError("Invalid anonymous detail response")
        return payload
