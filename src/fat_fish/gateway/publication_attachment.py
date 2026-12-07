"""Read a native attachment for a version-bound Bilibili Word edit."""
import asyncio
from pathlib import PureWindowsPath

import aiohttp

from fat_fish.external_platform.publication_word import (
    MAX_PUBLICATION_WORD_BYTES,
    read_publication_word_body,
)
from fat_fish.integrations.text_files import fetch_bytes, read_materialized


async def edited_publication_body(event, allowed, *, operation, version, digest):
    from astrbot.core.utils.astrbot_path import get_astrbot_temp_path

    parts = event.get_messages()
    files = [part for part in parts if type(part).__name__ == "File"]
    if (len(files) != 1 or any(type(part).__name__ not in {"Plain", "File", "Reply"} for part in parts)
            or PureWindowsPath(str(files[0].name)).suffix.lower() != ".docx"):
        raise ValueError("Expected one native Word file")
    if not await asyncio.to_thread(allowed):
        raise PermissionError("Word import permission revoked")
    part = files[0]
    limit = MAX_PUBLICATION_WORD_BYTES
    path = getattr(part, "file_", None)
    root = get_astrbot_temp_path()
    try:
        if path and root:
            raw = await asyncio.to_thread(read_materialized, path, root, limit)
        else:
            raw = await fetch_bytes(str(getattr(part, "url", "") or ""), limit)
    except aiohttp.ClientError as exc:
        raise OSError("Word attachment download failed") from exc
    if not await asyncio.to_thread(allowed):
        raise PermissionError("Word import permission revoked")
    return await asyncio.to_thread(read_publication_word_body, raw, operation=operation,
                                   version=version, digest=digest)
