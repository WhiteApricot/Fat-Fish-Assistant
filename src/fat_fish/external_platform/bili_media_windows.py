"""Decode one verified media file in a native Windows LPAC."""

import hashlib
import hmac
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
from time import monotonic, sleep

from fat_fish.external_platform.bili_media import PUBLIC_MEDIA_DOWNLOAD_SECONDS, MediaSandboxUnavailable
from fat_fish.external_platform.tool_scratch import tool_scratch
from fat_fish.external_platform.windows_appcontainer import AppContainer


_FFMPEG = "FFA_BILI_MEDIA_WINDOWS_FFMPEG"
_MAX_INPUT = 12 * 1024 * 1024
_MAX_OUTPUT = 384_000
_MEMORY_BYTES = 384 * 1024 * 1024
_DECODE_SECONDS = 24
_CLEANUP_SECONDS = 8
_EXTERNAL_CALL_SECONDS = 15
_EXTERNAL_MEDIA_FIELDS = {"audio_transcription", "vision_analysis"}
_MEDIA_FIELDS = _EXTERNAL_MEDIA_FIELDS | {"frames", "screenshot", "audio_sample"}


def configuration():
    executable = Path(os.getenv(_FFMPEG, ""))
    pin = os.getenv(_FFMPEG + "_SHA256", "")
    if executable.is_absolute() and executable.suffix.lower() == ".exe" and re.fullmatch(r"[0-9a-f]{64}", pin):
        return executable, pin
    return None


def read_task_budget(payload, checkpoint=None):
    evidence = (checkpoint or {}).get("context_evidence", {})
    metadata = evidence.get("metadata", {})
    duration = metadata.get("duration_seconds")
    exploration_sample = ({"comments", "danmaku"} <= evidence.keys() and "local_media" not in evidence
                          and len(metadata.get("parts", ())) == 1 and type(duration) is int and 1 <= duration <= 90)
    if sys.platform != "win32" or not (_MEDIA_FIELDS.intersection(payload) or exploration_sample) or configuration() is None:
        return None
    seconds = PUBLIC_MEDIA_DOWNLOAD_SECONDS + _DECODE_SECONDS + _CLEANUP_SECONDS
    if _EXTERNAL_MEDIA_FIELDS.intersection(payload):
        seconds += _EXTERNAL_CALL_SECONDS
    return seconds, seconds + 5


def decode(source, scratch, commands, *, timeout=6):
    config = configuration()
    if config is None or not 1 <= len(commands) <= 5:
        raise MediaSandboxUnavailable("Bounded native media runtime unavailable")
    source = Path(source)
    media = source.lstat()
    if (not stat.S_ISREG(media.st_mode) or not 8 <= media.st_size <= _MAX_INPUT
            or getattr(media, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("Media sample outside input budget")
    executable, expected = config
    deadline = monotonic() + _DECODE_SECONDS
    try:
        with tool_scratch("decoder-", parent=scratch) as directory, AppContainer() as box:
            staged = Path(directory) / "ffmpeg.exe"
            shutil.copyfile(executable.resolve(strict=True), staged)
            with staged.open("rb") as stream:
                if not hmac.compare_digest(hashlib.file_digest(stream, "sha256").hexdigest(), expected):
                    raise MediaSandboxUnavailable("Native media executable integrity mismatch")
            box.grant(directory)
            source = box.grant(source)
            box.grant(staged, access="execute")
            return [_decode_sample(box, staged, source, directory, command, min(timeout, deadline - monotonic()))
                    for command in commands]
    except MediaSandboxUnavailable:
        raise
    except OSError as error:
        raise MediaSandboxUnavailable("Windows AppContainer could not run the media decoder") from error


def _decode_sample(box, executable, source, directory, command, timeout):
    if timeout <= 0:
        raise subprocess.TimeoutExpired("isolated FFmpeg", _DECODE_SECONDS)
    args = [value if value != "@sample" else str(source) for value in command]
    input_index = args.index("-i")
    args[input_index:input_index] = ["-protocol_whitelist", "file,pipe", "-f", "mov",
                                    "-enable_drefs", "0", "-use_absolute_path", "0"]
    options = ["-nostdin", "-hide_banner", "-threads", "1", "-filter_threads", "1"]
    read_fd, write_fd = os.pipe()
    with (os.fdopen(read_fd, "rb") as read, os.fdopen(write_fd, "wb") as write,
          open(os.devnull, "rb") as null_input, open(os.devnull, "wb") as null_error):
        os.set_blocking(read_fd, False)
        process = box.start([executable, *options, *args], cwd=directory, env={}, stdin=null_input,
                            stdout=write, stderr=null_error, memory_bytes=_MEMORY_BYTES)
        write.close()
        try:
            deadline = monotonic() + timeout
            sample = _read_sample(read.fileno(), deadline, timeout)
            code = process.wait(max(0, deadline - monotonic()))
        finally:
            process.close()
        if code in {0xC0000135, 0xC0000142}:
            raise MediaSandboxUnavailable("Windows media decoder initialization failed")
        return sample if code == 0 else b""


def _read_sample(fd, deadline, timeout):
    sample = bytearray()
    while monotonic() < deadline:
        try:
            chunk = os.read(fd, min(65536, _MAX_OUTPUT + 1 - len(sample)))
        except BlockingIOError:
            sleep(.01)
            continue
        if not chunk:
            return bytes(sample)
        sample.extend(chunk)
        if len(sample) > _MAX_OUTPUT:
            raise ValueError("Invalid isolated media output")
    raise subprocess.TimeoutExpired("isolated FFmpeg", timeout)
