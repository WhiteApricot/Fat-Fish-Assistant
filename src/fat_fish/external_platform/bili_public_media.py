"""Acquire a bounded anonymous Bilibili video and consume it in private scratch."""

import json
import os
from pathlib import Path
import re

from fat_fish.external_platform.bili_media import _pinned_path
from fat_fish.external_platform.tool_scratch import tool_scratch
from fat_fish.integrations.bilibili_read import _run_read_process, resolve, whale_public_tool_environment


def public_media_reference(target, cid, duration):
    reference = resolve(target)
    if (reference is None or reference.kind != "video" or not reference.native_id.startswith("BV")
            or not isinstance(cid, str) or not re.fullmatch(r"[1-9][0-9]{0,23}", cid)
            or type(duration) is not int or not 1 <= duration <= 90):
        return None
    return reference


def capture_public_media(reference, cid, duration, workspace, consume):
    cli = Path(os.getenv("FFA_BILI_WHALE_CLI") or "")
    if not cli.is_absolute() or cli.name != "bili.mjs" or not cli.is_file():
        raise ValueError("Fixed BiliWhale tool unavailable")
    launcher, ffmpeg = (_pinned_path(key) for key in ("FFA_BILI_MEDIA_LAUNCHER", "FFA_BILI_MEDIA_FFMPEG"))
    workspace.mkdir(mode=0o700, exist_ok=True)
    if (workspace.is_symlink() or workspace.stat().st_uid != os.geteuid()
            or workspace.stat().st_mode & 0o077
            or workspace.is_relative_to("/tmp") or workspace.is_relative_to("/var/tmp")):
        raise PermissionError("Private media workspace required")
    bridge = Path(__file__).with_name("bili_public_video.mjs")
    with tool_scratch("ffa-bili-media-", parent=workspace) as scratch:
        env = whale_public_tool_environment(scratch)
        result = _run_read_process(
            ["node", str(bridge), str(cli.parent), reference.native_id, cid, str(duration), scratch],
            cwd=scratch, env=env, timeout=23,
        )
        if result.returncode or not 0 < len(result.stdout) <= 1024:
            raise OSError("Public media source unavailable")
        proof = json.loads(result.stdout)
        source = Path(scratch) / "public.mp4"
        if (not isinstance(proof, dict) or proof.get("bvid") != reference.native_id or proof.get("cid") != cid
                or type(proof.get("duration")) is not int or proof["duration"] != duration
                or type(proof.get("bytes")) is not int or not 8 <= proof["bytes"] <= 12 * 1024 * 1024
                or source.is_symlink() or source.stat().st_size != proof["bytes"]):
            raise ValueError("Public media source changed")
        env.update(FFA_BILI_MEDIA_SCRATCH=scratch, FFA_BILI_MEDIA_FFMPEG=str(ffmpeg))
        return consume(launcher, source, scratch, env)
