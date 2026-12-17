"""Acquire a bounded public Bilibili video and consume it in private scratch."""

import json
import logging
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

from fat_fish.external_platform.bili_media import (
    PUBLIC_MEDIA_DOWNLOAD_SECONDS, _pinned_path, media_tools_configured, private_media_directory,
)
from fat_fish.external_platform.tool_scratch import tool_scratch
from fat_fish.integrations.bilibili_read import BiliTrafficPaused, _run_read_process, resolve, video_read_environment as whale_public_tool_environment


_REDIRECT_FLAGS = {"https", "safe_cdn", "official_backup", "same_path", "same_query", "exact_response", "followed"}
_REDIRECT_LOCATIONS = ("missing", "absolute", "network_relative", "relative", "invalid")

PUBLIC_MEDIA_FAILURES = {
    "tool_unavailable": "公开视频下载工具暂不可用，截图未生成。",
    "metadata_unavailable": "这次没能读取视频的公开信息，截图未生成。",
    "source_changed": "视频的分 P 或时长与已核验来源不一致，截图未生成。",
    "platform_restricted": "B 站当前限制了这次公开媒体读取，截图未生成。",
    "playback_unavailable": "B 站未返回这个视频的可用播放地址，截图未生成。",
    "preview_only": "B 站只提供试看片段，无法确认请求时刻的截图。",
    "progressive_unavailable": "B 站没有提供可直接下载的单个视频文件，截图未生成。",
    "over_budget": "视频文件超过本次截图的 12 MiB 下载上限，截图未生成。",
    "unsafe_source": "B 站返回的媒体地址未通过安全校验，截图未生成。",
    "media_redirect": "视频下载被重定向，本次未取得可核验的截图。",
    "download_unavailable": "这次没能下载公开视频，截图未生成。",
    "download_timeout": "公开视频下载超时，截图未生成。",
    "invalid_media": "下载的视频与预期格式或长度不符，截图未生成。",
}


class PublicMediaUnavailable(OSError):
    def __init__(self, code):
        self.code = code if isinstance(code, str) and code in PUBLIC_MEDIA_FAILURES else "download_unavailable"
        super().__init__(PUBLIC_MEDIA_FAILURES[self.code])


def public_media_reference(target, cid, duration):
    reference = resolve(target)
    if (reference is None or reference.kind != "video" or not reference.native_id.startswith("BV")
            or not isinstance(cid, str) or not re.fullmatch(r"[1-9][0-9]{0,23}", cid)
            or type(duration) is not int or not 1 <= duration <= 90):
        return None
    return reference


def _log_media_redirects(redirects):
    # Child output can contain remote response data. Log only the fixed diagnostic schema.
    if not isinstance(redirects, list) or not 1 <= len(redirects) <= 2:
        return
    for hop in redirects:
        if (not isinstance(hop, dict) or set(hop) != _REDIRECT_FLAGS | {"status", "location"}
                or type(hop["status"]) is not int or not 300 <= hop["status"] < 400
                or hop["location"] not in _REDIRECT_LOCATIONS
                or any(type(hop[field]) is not bool for field in _REDIRECT_FLAGS)):
            return
    logging.getLogger("astrbot").info("FFA Bilibili media redirect %s", json.dumps(redirects, separators=(",", ":")))


def capture_public_media(reference, cid, duration, workspace, consume):
    cli = Path(os.getenv("FFA_BILI_WHALE_CLI") or "")
    if not cli.is_absolute() or cli.name != "bili.mjs" or not cli.is_file():
        raise PublicMediaUnavailable("tool_unavailable")
    if sys.platform == "win32":
        if not media_tools_configured():
            raise ValueError("Bounded Windows media runtime unavailable")
        launcher, ffmpeg = None, None
    else:
        launcher, ffmpeg = (_pinned_path(key) for key in ("FFA_BILI_MEDIA_LAUNCHER", "FFA_BILI_MEDIA_FFMPEG"))
    private_media_directory(workspace)
    bridge = Path(__file__).with_name("bili_public_video.mjs")
    with tool_scratch("ffa-bili-media-", parent=workspace) as scratch:
        try:
            env = whale_public_tool_environment(scratch)
            result = _run_read_process(
                ["node", str(bridge), str(cli.parent), reference.native_id, cid, str(duration), scratch],
                cwd=scratch, env=env, timeout=PUBLIC_MEDIA_DOWNLOAD_SECONDS,
            )
        except BiliTrafficPaused:
            raise PublicMediaUnavailable("platform_restricted") from None
        except subprocess.TimeoutExpired:
            raise PublicMediaUnavailable("download_timeout") from None
        if result.returncode == 4:
            raise PublicMediaUnavailable("platform_restricted")
        if not 0 < len(result.stdout) <= 1024:
            raise PublicMediaUnavailable("download_unavailable")
        try:
            proof = json.loads(result.stdout)
        except (UnicodeError, ValueError):
            raise PublicMediaUnavailable("invalid_media") from None
        if result.returncode:
            code = None
            if result.returncode == 3 and isinstance(proof, dict):
                if set(proof) == {"error"}:
                    code = proof["error"]
                elif set(proof) == {"error", "redirects"} and proof["error"] == "media_redirect":
                    code = "media_redirect"
                    _log_media_redirects(proof["redirects"])
            raise PublicMediaUnavailable(code)
        source = Path(scratch) / "public.mp4"
        try:
            attributes = source.lstat()
        except OSError:
            raise PublicMediaUnavailable("invalid_media") from None
        if (not isinstance(proof, dict) or proof.get("bvid") != reference.native_id or proof.get("cid") != cid
                or type(proof.get("duration")) is not int or proof["duration"] != duration
                or type(proof.get("bytes")) is not int or not 8 <= proof["bytes"] <= 12 * 1024 * 1024
                or not stat.S_ISREG(attributes.st_mode) or source.is_symlink()
                or getattr(attributes, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or attributes.st_size != proof["bytes"]):
            raise PublicMediaUnavailable("invalid_media")
        if ffmpeg is not None:
            env.update(FFA_BILI_MEDIA_SCRATCH=scratch, FFA_BILI_MEDIA_FFMPEG=str(ffmpeg))
        return consume(launcher, source, scratch, env)
