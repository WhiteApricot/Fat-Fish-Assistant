"""Decode bounded media in an unprivileged, networkless WSL task."""
import json
import os
from pathlib import Path, PurePosixPath
import re
import sys
from uuid import uuid4

from fat_fish.external_platform.bili_media import PUBLIC_MEDIA_DOWNLOAD_SECONDS, MediaSandboxUnavailable
from fat_fish.external_platform.dsh_wsl import MAX_WSL_COLD_START_SECONDS, DshWslTiming, _environment, _wsl, stop_guest
from fat_fish.external_platform.process_fence import record_guard
from fat_fish.external_platform.process_priority import ProcessCleanupUnconfirmed
from fat_fish.integrations.bilibili_read import _run_read_process


_WORKER = Path(__file__).with_name("bili_media_wsl_worker.py")
_GATE = Path(__file__).with_name("dsh_wsl_worker.py")
MAX_INPUT = 12 * 1024 * 1024
MAX_OUTPUT = 384_000
_GUEST_DECODER_SECONDS = 24
_WSL_MEDIA_TIMING = DshWslTiming(MAX_WSL_COLD_START_SECONDS, _GUEST_DECODER_SECONDS)
_EXTERNAL_MEDIA_FIELDS = {"audio_transcription", "vision_analysis"}
_MEDIA_FIELDS = _EXTERNAL_MEDIA_FIELDS | {"frames", "screenshot"}


def configuration():
    distro = os.getenv("FFA_BILI_MEDIA_WSL_DISTRO", "")
    uid = os.getenv("FFA_BILI_MEDIA_WSL_UID", "")
    ffmpeg = PurePosixPath(os.getenv("FFA_BILI_MEDIA_FFMPEG", ""))
    digest = os.getenv("FFA_BILI_MEDIA_FFMPEG_SHA256", "")
    bwrap = PurePosixPath(os.getenv("FFA_BILI_MEDIA_WSL_BWRAP", "/usr/bin/bwrap"))
    wrapper_digest = os.getenv("FFA_BILI_MEDIA_WSL_BWRAP_SHA256", "")
    if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", distro)
            or not re.fullmatch(r"[1-9][0-9]{0,5}", uid)
            or not ffmpeg.is_absolute() or ".." in ffmpeg.parts
            or not bwrap.is_absolute() or ".." in bwrap.parts
            or (str(bwrap) != "/usr/bin/bwrap" or wrapper_digest)
            and not re.fullmatch(r"[0-9a-f]{64}", wrapper_digest)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)):
        return None
    return distro, uid, str(ffmpeg), digest, str(bwrap), wrapper_digest


def read_task_budget(payload, checkpoint=None):
    evidence = (checkpoint or {}).get("context_evidence", {})
    metadata = evidence.get("metadata", {})
    duration = metadata.get("duration_seconds")
    exploration_sample = ({"comments", "danmaku"} <= evidence.keys() and "local_media" not in evidence
                          and len(metadata.get("parts", ())) == 1 and type(duration) is int and 1 <= duration <= 90)
    if sys.platform != "win32" or not (_MEDIA_FIELDS.intersection(payload) or exploration_sample) or configuration() is None:
        return None
    # Include download, client launch, Windows Job teardown and the independent guest control call.
    seconds = PUBLIC_MEDIA_DOWNLOAD_SECONDS + _WSL_MEDIA_TIMING.slice + _WSL_MEDIA_TIMING.cleanup_reserve
    if _EXTERNAL_MEDIA_FIELDS.intersection(payload):
        seconds += 15  # The optional, existing one-shot ASR or vision request follows local extraction.
    return seconds, seconds + 5


def _extract_chunks(output, count):
    chunks = []
    cursor = 0
    for _ in range(count):
        size = int.from_bytes(output[cursor:cursor + 4], "big")
        cursor += 4
        if size > MAX_OUTPUT or len(output) < cursor + size:
            raise ValueError("Invalid media sample size")
        chunks.append(output[cursor:cursor + size])
        cursor += size
    if cursor != len(output):
        raise ValueError("Unexpected trailing media sample")
    return chunks


def decode(source, scratch, commands):
    config = configuration()
    if config is None or not 1 <= len(commands) <= 5:
        raise ValueError("Bounded Windows media runtime unavailable")
    distro, uid, ffmpeg, digest, bwrap, wrapper_digest = config
    with source.open("rb") as stream:
        payload = stream.read(MAX_INPUT + 1)
    if not 8 <= len(payload) <= MAX_INPUT:
        raise ValueError("Media sample outside input budget")
    worker = _WORKER.read_text(encoding="utf-8")
    gate = _GATE.read_text(encoding="utf-8")
    name = "ffa-dsh-" + uuid4().hex  # Use the shared WSL unit supervisor and recovery fence.
    address = json.dumps([distro, name])
    launch = [*_wsl(distro), "/usr/bin/python3", "-IS", "-c", gate, "launch", name,
              "/usr/bin/systemd-run", "--system", "--quiet", "--wait", "--pipe", "--collect",
              "--unit=" + name, "--uid=" + uid, "-p", "RuntimeDirectory=" + name,
              "-p", "RuntimeDirectoryMode=0700", "-p", "UMask=0077", "-p", "KillMode=control-group",
              "-p", "PrivateNetwork=yes", "-p", "NoNewPrivileges=yes",
              "-p", "TimeoutStopSec=3s", "-p", f"RuntimeMaxSec={_GUEST_DECODER_SECONDS}s",
              "-p", "MemoryMax=384M", "-p", "CPUQuota=100%", "-p", "TasksMax=32",
              "/usr/bin/python3", "-IS", "-c", worker, name, ffmpeg, digest,
              bwrap, wrapper_digest or "-", json.dumps(commands)]
    record_guard("wsl_dsh", address)
    try:
        result = _run_read_process(launch, cwd=scratch, env=_environment(),
                                   timeout=_WSL_MEDIA_TIMING.slice, input_bytes=payload)
    finally:
        try:
            stop_guest(address)
        except (OSError, ValueError) as error:
            raise ProcessCleanupUnconfirmed("Windows media sandbox teardown not confirmed") from error
    if result.returncode:
        raise MediaSandboxUnavailable("WSL media sandbox refused the sample")
    return _extract_chunks(result.stdout, len(commands))
