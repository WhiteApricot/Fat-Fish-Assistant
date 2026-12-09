"""Trusted guest worker. FFmpeg receives only a read-only sample and writable pipes."""
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys


def _trusted_binary(path, digest):
    executable = Path(path)
    attributes = executable.stat()
    if (not executable.is_absolute() or executable.resolve(strict=True) != executable
            or not stat.S_ISREG(attributes.st_mode) or not os.access(executable, os.X_OK)
            or attributes.st_mode & 0o022):
        raise ValueError("Untrusted WSL media tool")
    if digest == "-" and executable == Path("/usr/bin/bwrap") and attributes.st_uid == 0:
        return executable
    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("Missing media tool digest")
    with executable.open("rb") as stream:
        if not hmac.compare_digest(hashlib.file_digest(stream, "sha256").hexdigest(), digest):
            raise ValueError("Media tool digest changed")
    return executable


def run(name, executable, digest, wrapper, wrapper_digest, operations):
    if not re.fullmatch(r"ffa-dsh-[0-9a-f]{32}", name) or os.geteuid() == 0:
        raise PermissionError("Untrusted WSL media task")
    scratch = Path("/run") / name
    permit = Path("/run/ffa-dsh-wsl") / name
    attributes = scratch.lstat()
    if not permit.is_file() or not stat.S_ISDIR(attributes.st_mode) or (
            attributes.st_uid != os.geteuid() or attributes.st_mode & 0o077):
        raise PermissionError("Missing private WSL media task workspace")
    tool = _trusted_binary(executable, digest)
    bwrap = _trusted_binary(wrapper, wrapper_digest)
    media = sys.stdin.buffer.read(12 * 1024 * 1024 + 1)
    if not 8 <= len(media) <= 12 * 1024 * 1024:
        raise ValueError("Media input budget exceeded")
    sample = scratch / "input.mp4"
    with sample.open("xb") as output:
        output.write(media)
    commands = json.loads(operations)
    if not isinstance(commands, list) or not 1 <= len(commands) <= 5:
        raise ValueError("Invalid media sample command count")
    base = [str(bwrap), "--unshare-all", "--die-with-parent", "--new-session",
            "--ro-bind", "/usr", "/usr", "--ro-bind-try", "/lib", "/lib",
            "--ro-bind-try", "/lib64", "/lib64", "--proc", "/proc", "--dev", "/dev",
            "--tmpfs", "/tmp", "--ro-bind", str(tool), "/ffa-ffmpeg",
            "--ro-bind", str(sample), "/input.mp4", "--clearenv", "--chdir", "/",
            "/ffa-ffmpeg", "-nostdin", "-protocol_whitelist", "file,pipe", "-threads", "1",
            "-filter_threads", "1"]
    for args in commands:
        if (not permit.is_file() or not isinstance(args, list) or len(args) > 28 or
                args.count("@sample") != 1 or args[-1] != "pipe:1"):
            raise PermissionError("Invalid or revoked media sampling operation")
        bounded = ["/input.mp4" if arg == "@sample" else arg for arg in args]
        output = subprocess.run([*base, *bounded], stdin=subprocess.DEVNULL, capture_output=True, timeout=4,
                                env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"})
        data = output.stdout if output.returncode == 0 and len(output.stdout) <= 384_000 else b""
        sys.stdout.buffer.write(len(data).to_bytes(4, "big") + data)


if __name__ == "__main__":
    try:
        run(*sys.argv[1:])
    except (OSError, ValueError, subprocess.SubprocessError):
        raise SystemExit(3) from None
