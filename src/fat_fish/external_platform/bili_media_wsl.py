"""Decode bounded media in an unprivileged, networkless WSL task."""
import json
import os
from pathlib import Path, PurePosixPath
import re
from uuid import uuid4

from fat_fish.external_platform.dsh_wsl import _environment, _wsl, stop_guest
from fat_fish.external_platform.process_fence import record_guard
from fat_fish.external_platform.process_priority import ProcessCleanupUnconfirmed
from fat_fish.integrations.bilibili_read import _run_read_process


_WORKER = Path(__file__).with_name("bili_media_wsl_worker.py")
_GATE = Path(__file__).with_name("dsh_wsl_worker.py")
MAX_INPUT = 12 * 1024 * 1024
MAX_OUTPUT = 384_000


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
              "-p", "TimeoutStopSec=3s", "-p", "RuntimeMaxSec=24s",
              "-p", "MemoryMax=384M", "-p", "CPUQuota=100%", "-p", "TasksMax=32",
              "/usr/bin/python3", "-IS", "-c", worker, name, ffmpeg, digest,
              bwrap, wrapper_digest or "-", json.dumps(commands)]
    record_guard("wsl_dsh", address)
    try:
        result = _run_read_process(launch, cwd=scratch, env=_environment(), timeout=26, input_bytes=payload)
    finally:
        try:
            stop_guest(address)
        except (OSError, ValueError) as error:
            raise ProcessCleanupUnconfirmed("Windows media sandbox teardown not confirmed") from error
    if result.returncode:
        raise OSError("WSL media sandbox refused the sample")
    return _extract_chunks(result.stdout, len(commands))
