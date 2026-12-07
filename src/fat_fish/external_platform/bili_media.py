"""Bounded BiliWhale media sampling through an explicitly pinned sandbox launcher."""

import hashlib
import hmac
import json
from math import log10, sqrt
import os
from pathlib import Path
import re
from struct import iter_unpack
import subprocess
import sys

from fat_fish.external_platform.tool_scratch import tool_scratch
from fat_fish.integrations.bilibili_read import (
    _finish_blocking_read, _run_read_process, resolve, whale_tool_environment,
)


def media_tools_configured():
    return sys.platform.startswith("linux") and all(os.getenv(name) for name in (
        "FFA_EXTERNAL_CGROUP", "FFA_BILI_MEDIA_LAUNCHER", "FFA_BILI_MEDIA_LAUNCHER_SHA256",
        "FFA_BILI_MEDIA_FFMPEG", "FFA_BILI_MEDIA_FFMPEG_SHA256",
    ))


def _pinned_path(name):
    requested = Path(os.getenv(name) or "")
    expected = os.getenv(name + "_SHA256") or ""
    if not requested.is_absolute() or not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ValueError("Media tooling needs an absolute path and a SHA256 pin")
    executable = requested.resolve(strict=True)
    if not executable.is_file() or not os.access(executable, os.X_OK):
        raise OSError("Media executable unavailable")
    with executable.open("rb") as stream:
        if not hmac.compare_digest(hashlib.file_digest(stream, "sha256").hexdigest(), expected):
            raise ValueError("Media tool integrity mismatch")
    return executable


async def read_video_frames(target, *, cid, duration, include_audio=False):
    reference = resolve(target)
    if (not media_tools_configured() or reference is None or reference.kind != "video"
            or not reference.native_id.startswith("BV") or not isinstance(cid, str)
            or not re.fullmatch(r"[1-9][0-9]{0,23}", cid) or type(duration) is not int or not 1 <= duration <= 90):
        return {"status": "unavailable", "reason": "不支持当前视频、分 P 或安全媒体配置"}
    try:
        return await _finish_blocking_read(_capture, reference, cid, duration, include_audio)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {"status": "unavailable", "reason": "未取得预算内的视频画面样本"}


def _capture(reference, cid, duration, include_audio):
    cli = Path(os.getenv("FFA_BILI_WHALE_CLI") or "")
    profile = Path(os.getenv("FFA_BILI_WHALE_PROFILE_DIR") or "")
    uid = os.getenv("FFA_BILI_BOT_UID") or ""
    if (not cli.is_absolute() or cli.name != "bili.mjs" or not cli.is_file()
            or not profile.is_absolute() or not (profile / ".bili-ai" / "credentials.json").is_file()
            or not re.fullmatch(r"[1-9][0-9]{0,23}", uid)):
        raise ValueError("Independent Bot profile required for video media")
    launcher, ffmpeg = (_pinned_path(key) for key in ("FFA_BILI_MEDIA_LAUNCHER", "FFA_BILI_MEDIA_FFMPEG"))
    scratch_root = profile.resolve(strict=True) / "ffa-media"
    scratch_root.mkdir(mode=0o700, exist_ok=True)
    if (scratch_root.is_symlink() or scratch_root.stat().st_uid != os.geteuid()
            or scratch_root.stat().st_mode & 0o077
            or scratch_root.is_relative_to("/tmp") or scratch_root.is_relative_to("/var/tmp")):
        raise PermissionError("Private media working directory required")
    env = whale_tool_environment(profile)
    env.update(FFMPEG=str(launcher), FFA_BILI_MEDIA_FFMPEG=str(ffmpeg), FFA_BILI_MEDIA_BOT=uid)
    bridge = Path(__file__).with_name("bili_video_frames.mjs")
    with tool_scratch("ffa-bili-media-", parent=scratch_root) as scratch:
        env["FFA_BILI_MEDIA_SCRATCH"] = scratch
        result = _run_read_process(
            ["node", str(bridge), str(cli.parent), reference.native_id, cid, str(duration), scratch],
            cwd=scratch, env=env, timeout=34,
        )
        evidence = _project_frames(result, reference, cid, duration)
        if include_audio:
            evidence["audio"] = _sample_audio(launcher, scratch, env)
            evidence["coverage"] = "受限画面与音频样本。未理解画面内容、转写音频或验证完整阅读。"
    return evidence


def _project_frames(result, reference, cid, duration):
    if result.returncode or not 0 < len(result.stdout) < 8192:
        raise OSError("Media tool did not return verified sample metadata")
    data = json.loads(result.stdout)
    if (not isinstance(data, dict) or data.get("bvid") != reference.native_id or data.get("cid") != cid
            or data.get("duration") != duration or type(data.get("bytes")) is not int
            or not 8 <= data["bytes"] <= 12 * 1024 * 1024 or type(data.get("sheet_bytes")) is not int
            or not 0 < data["sheet_bytes"] <= 2 * 1024 * 1024):
        raise ValueError("Sample metadata does not match the requested video")
    times = data.get("frame_seconds")
    if (not isinstance(times, list) or len(times) != 4 or
            any(type(second) not in {int, float} or not 0 < second < duration for second in times)
            or times != sorted(set(times))):
        raise ValueError("Invalid video sampling times")
    return {
        "status": "partial",
        "source": {"kind": "video", "native_id": reference.native_id, "url": reference.url},
        "cid": cid,
        "duration_seconds": duration,
        "requested_sample_seconds": times,
        "media_bytes": data["bytes"],
        "sample_sheet_bytes": data["sheet_bytes"],
        "coverage": "已生成受限画面样本。时间表示抽帧请求，未核验画面含义、音频或完整阅读。",
    }


def _sample_audio(launcher, scratch, env):
    files = list(Path(scratch).glob("*.mp4"))
    if len(files) != 1:
        return {"status": "unavailable", "reason": "未取得可核验的音频容器"}
    try:
        pcm = extract_audio_pcm(launcher, files[0], scratch, env)
    except (OSError, subprocess.TimeoutExpired):
        return {"status": "unavailable", "reason": "音轨不可用，或未在预算内完成音频采样"}
    count = len(pcm) // 2
    rms = sqrt(sum(value * value for (value,) in iter_unpack("<h", pcm)) / count)
    return {
        "status": "sampled",
        "sample_rate_hz": 16_000,
        "channel_count": 1,
        "covered_seconds": count / 16_000,
        "rms_dbfs": round(20 * log10(rms / 32768), 2) if rms else None,
        "coverage": "零点开始的受限音频信号测量。未转写或识别声音含义。",
    }


def extract_audio_pcm(launcher, source, scratch, env):
    sample = _run_read_process(
        [str(launcher), "-loglevel", "error", "-i", str(source), "-map", "0:a:0",
         "-t", "12", "-ac", "1", "-ar", "16000", "-f", "s16le", "pipe:1"],
        cwd=scratch, env=env, timeout=6,
    )
    if sample.returncode or not 0 < len(sample.stdout) <= 384_000 or len(sample.stdout) % 2:
        raise OSError("Audio track unavailable")
    return sample.stdout
