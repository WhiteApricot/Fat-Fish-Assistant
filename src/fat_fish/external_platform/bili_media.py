"""Bounded BiliWhale media sampling through an explicitly pinned sandbox launcher."""

import hashlib
import hmac
from io import BytesIO
import json
from math import log10, sqrt
import os
from pathlib import Path
import re
import stat
from struct import iter_unpack
import subprocess
import sys

from fat_fish.external_platform.tool_scratch import tool_scratch
from fat_fish.integrations.bilibili_read import (
    _finish_blocking_read, _run_read_process, resolve, whale_tool_environment,
)


PUBLIC_MEDIA_DOWNLOAD_SECONDS = 23
MAX_SCREENSHOT_BYTES = 128 * 1024


class MediaSandboxUnavailable(OSError):
    """The configured local decoder could not run in its required isolation."""


def media_tools_configured():
    if sys.platform == "win32":
        from fat_fish.external_platform.bili_media_windows import configuration

        return configuration() is not None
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


def private_media_directory(workspace):
    if not workspace.is_absolute():
        raise PermissionError("Absolute media workspace required")
    workspace.mkdir(mode=0o700, exist_ok=True)
    attributes = workspace.lstat()
    if (not stat.S_ISDIR(attributes.st_mode) or workspace.is_symlink()
            or getattr(attributes, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise PermissionError("Private media workspace required")
    if os.name != "nt" and (attributes.st_uid != os.geteuid() or attributes.st_mode & 0o077
                            or workspace.is_relative_to("/tmp") or workspace.is_relative_to("/var/tmp")):
        raise PermissionError("Private media workspace required")


async def read_video_frames(target, *, cid, duration, include_audio=False, public_workspace=None):
    reference = resolve(target)
    if (not media_tools_configured() or reference is None or reference.kind != "video"
            or not reference.native_id.startswith("BV") or not isinstance(cid, str)
            or not re.fullmatch(r"[1-9][0-9]{0,23}", cid) or type(duration) is not int or not 1 <= duration <= 90):
        return {"status": "unavailable", "reason": "不支持当前视频、分 P 或安全媒体配置"}
    try:
        if public_workspace is not None:
            return await _finish_blocking_read(_capture_public, reference, cid, duration, include_audio, public_workspace)
        return await _finish_blocking_read(_capture, reference, cid, duration, include_audio)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {"status": "unavailable", "reason": "未取得预算内的视频画面样本"}


_AUDIO_DOWNLOAD_REASONS = {
    "tool_unavailable": "公开视频下载工具暂不可用。",
    "metadata_unavailable": "这次没能读取视频的公开信息。",
    "source_changed": "视频分 P 或时长与已核验来源不一致。",
    "platform_restricted": "B 站当前限制了这次公开媒体读取。",
    "playback_unavailable": "B 站未返回这个视频的匿名播放地址。",
    "preview_only": "B 站只提供试看片段，无法取得可核验的音频样本。",
    "progressive_unavailable": "B 站没有提供可直接下载的单个视频文件。",
    "over_budget": "媒体文件超过本次采样的 12 MiB 下载上限。",
    "unsafe_source": "B 站返回的媒体地址未通过安全校验。",
    "media_redirect": "媒体下载被重定向，本次未取得可核验的音频样本。",
    "download_timeout": "公开视频下载超时。",
    "invalid_media": "下载的媒体与预期格式或长度不符。",
}


async def read_video_audio(target, *, cid, duration, public_workspace):
    from fat_fish.external_platform.bili_public_media import PublicMediaUnavailable, public_media_reference

    reference = public_media_reference(target, cid, duration)
    if reference is None or not media_tools_configured():
        return {"status": "unavailable", "reason": "当前视频、分 P 或本地音频采样环境不支持采样。"}
    try:
        return await _finish_blocking_read(_capture_audio, reference, cid, duration, public_workspace)
    except PublicMediaUnavailable as error:
        return {"status": "unavailable", "failure_code": error.code,
                "reason": _AUDIO_DOWNLOAD_REASONS.get(error.code, "这次没能下载用于采样的公开媒体。")}
    except MediaSandboxUnavailable:
        return {"status": "unavailable", "reason": "本机隔离音频采样环境暂不可用。"}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {"status": "unavailable", "reason": "音轨不可用，或未在预算内完成音频采样。"}


def screenshot_time_valid(seconds, duration):
    return (type(seconds) in {int, float} and type(duration) is int
            and 0 <= seconds < duration <= 90)


async def read_video_screenshot(target, *, cid, duration, seconds, workspace):
    from fat_fish.external_platform.bili_public_media import PublicMediaUnavailable, public_media_reference

    reference = public_media_reference(target, cid, duration)
    if reference is None or not screenshot_time_valid(seconds, duration) or not media_tools_configured():
        return {"status": "unavailable", "reason": "当前视频、时间点或本地抽帧环境不支持截图。"}, None
    try:
        image = await _finish_blocking_read(_capture_screenshot, reference, cid, duration, seconds, workspace)
    except PublicMediaUnavailable as error:
        return {"status": "unavailable", "failure_code": error.code, "reason": str(error)}, None
    except MediaSandboxUnavailable:
        return {"status": "unavailable", "reason": "本机隔离抽帧环境暂不可用，截图未生成。"}, None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {"status": "unavailable", "reason": "本次没能从该视频取得可发送的截图。"}, None
    return {"status": "screenshot", "source": {"kind": "video", "native_id": reference.native_id,
                                               "url": reference.url}, "seconds": seconds}, image


def validate_screenshot(image):
    from PIL import Image

    if (not isinstance(image, bytes) or not 5 <= len(image) <= MAX_SCREENSHOT_BYTES
            or not image.startswith(b"\xff\xd8\xff") or not image.endswith(b"\xff\xd9")):
        raise ValueError("Invalid video screenshot")
    with Image.open(BytesIO(image), formats=("JPEG",)) as frame:
        if not 0 < min(frame.size) <= max(frame.size) <= 640:
            raise ValueError("Screenshot dimensions outside budget")
        frame.verify()
    return image


def _capture_screenshot(reference, cid, duration, seconds, workspace):
    from fat_fish.external_platform.bili_public_media import capture_public_media

    def extract(launcher, source, scratch, env):
        command = ["-loglevel", "error", "-ss", f"{seconds:.3f}", "-i", "@sample",
                   "-map", "0:v:0", "-an", "-frames:v", "1",
                   "-vf", "scale=640:640:force_original_aspect_ratio=decrease", "-q:v", "5",
                   "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"]
        image, = decode_media(launcher, source, scratch, env, [command])
        return validate_screenshot(image)

    return capture_public_media(reference, cid, duration, workspace, extract)


def _capture_audio(reference, cid, duration, workspace):
    from fat_fish.external_platform.bili_public_media import capture_public_media

    def extract(launcher, source, scratch, env):
        audio = _audio_signal(extract_audio_pcm(launcher, source, scratch, env))
        return {"status": "partial", "source": {"kind": "video", "native_id": reference.native_id,
                                                "url": reference.url}, "cid": cid, "duration_seconds": duration,
                "audio": audio, "coverage": audio["coverage"]}

    return capture_public_media(reference, cid, duration, workspace, extract)


def _capture(reference, cid, duration, include_audio):
    cli = Path(os.getenv("FFA_BILI_WHALE_CLI") or "")
    profile = Path(os.getenv("FFA_BILI_WHALE_PROFILE_DIR") or "")
    uid = os.getenv("FFA_BILI_BOT_UID") or ""
    if sys.platform == "win32":
        if not profile.is_absolute():
            raise ValueError("Absolute private media runtime path required")
        return _capture_public(reference, cid, duration, include_audio, profile.resolve(strict=True) / "ffa-media")
    if (not cli.is_absolute() or cli.name != "bili.mjs" or not cli.is_file()
            or not profile.is_absolute() or not (profile / ".bili-ai" / "credentials.json").is_file()
            or not re.fullmatch(r"[1-9][0-9]{0,23}", uid)):
        raise ValueError("Independent Bot profile required for video media")
    launcher, ffmpeg = (_pinned_path(key) for key in ("FFA_BILI_MEDIA_LAUNCHER", "FFA_BILI_MEDIA_FFMPEG"))
    scratch_root = profile.resolve(strict=True) / "ffa-media"
    private_media_directory(scratch_root)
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


def frame_commands(duration, *, view="frames"):
    scale = ("crop=iw:trunc(ih*0.32/2)*2:0:trunc(ih*0.57/2)*2,scale=640:-2"
             if view == "subtitle-strip" else "scale=320:-2")
    times = [round(duration * (index + .5) / 4, 2) for index in range(4)]
    commands = [["-loglevel", "error", "-ss", str(timestamp), "-i", "@sample",
                 "-map", "0:v:0", "-an", "-frames:v", "1", "-vf", scale,
                 "-q:v", "5", "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"]
                for timestamp in times]
    return times, commands


def decode_media(launcher, source, scratch, env, commands, *, timeout=6):
    if launcher is None and sys.platform == "win32":
        from fat_fish.external_platform.bili_media_windows import decode

        return decode(source, scratch, commands, timeout=timeout)
    output = []
    for command in commands:
        args = [str(source) if value == "@sample" else value for value in command]
        process = _run_read_process([str(launcher), *args], cwd=scratch, env=env, timeout=timeout)
        output.append(process.stdout if process.returncode == 0 else b"")
    return output


def require_jpegs(images):
    if len(images) != 4 or any(not 5 <= len(jpeg) <= 128 * 1024 or not jpeg.startswith(b"\xff\xd8\xff")
                               or not jpeg.endswith(b"\xff\xd9") for jpeg in images):
        raise ValueError("Unusable sampled JPEG")


def make_storyboard(images, *, quality=75):
    from PIL import Image

    require_jpegs(images)
    with Image.open(BytesIO(images[0]), formats=("JPEG",)) as first:
        width, height = first.size
    if not 0 < width <= 640 or not 0 < height <= 1920:
        raise ValueError("Storyboard dimensions outside sample budget")
    sheet = Image.new("RGB", (width * 2, height * 2))
    for index, image in enumerate(images):
        with Image.open(BytesIO(image), formats=("JPEG",)) as frame:
            if frame.size != (width, height):
                raise ValueError("Mismatched storyboard frame")
            sheet.paste(frame, ((index % 2) * width, (index // 2) * height))
    result = BytesIO()
    sheet.save(result, format="JPEG", quality=quality)
    return result.getvalue()


def _capture_public(reference, cid, duration, include_audio, workspace):
    from fat_fish.external_platform.bili_public_media import capture_public_media

    def extract(launcher, source, scratch, env):
        times, commands = frame_commands(duration)
        if include_audio:
            commands.append(_AUDIO_COMMAND)
        samples = decode_media(launcher, source, scratch, env, commands)
        sheet = make_storyboard(samples[:4])
        evidence = _frame_evidence({
            "bvid": reference.native_id, "cid": cid, "duration": duration, "bytes": source.stat().st_size,
            "sheet_bytes": len(sheet), "frame_seconds": times,
        }, reference, cid, duration)
        if include_audio:
            evidence["audio"] = _audio_signal(samples[-1])
            evidence["coverage"] = "受限画面与音频样本。未理解画面内容、转写音频或验证完整阅读。"
        return evidence

    return capture_public_media(reference, cid, duration, workspace, extract)


def _project_frames(result, reference, cid, duration):
    if result.returncode or not 0 < len(result.stdout) < 8192:
        raise OSError("Media tool did not return verified sample metadata")
    return _frame_evidence(json.loads(result.stdout), reference, cid, duration)


def _frame_evidence(data, reference, cid, duration):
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
    return _audio_signal(pcm)


def _audio_signal(pcm):
    if not 0 < len(pcm) <= 384_000 or len(pcm) % 2:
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


_AUDIO_COMMAND = ["-loglevel", "error", "-i", "@sample", "-map", "0:a:0", "-vn", "-t", "12",
                  "-ac", "1", "-ar", "16000", "-f", "s16le", "pipe:1"]


def extract_audio_pcm(launcher, source, scratch, env):
    sample, = decode_media(launcher, source, scratch, env, [_AUDIO_COMMAND])
    if not 0 < len(sample) <= 384_000 or len(sample) % 2:
        raise OSError("Audio track unavailable")
    return sample
