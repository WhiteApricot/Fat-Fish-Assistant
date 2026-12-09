"""Expose the packaged Windows decoder to the native Bilibili media sandbox."""

import base64
from importlib.metadata import PackageNotFoundError, distribution
import stat
import sys


_WINDOWS_FFMPEG = "FFA_BILI_MEDIA_WINDOWS_FFMPEG"
_WINDOWS_FFMPEG_DIGEST = "FFA_BILI_MEDIA_WINDOWS_FFMPEG_SHA256"


def windows_media_environment(instance, environment):
    """Use the SHA-256 in the installed, locked imageio-ffmpeg wheel record."""
    if sys.platform != "win32" or _WINDOWS_FFMPEG in environment or _WINDOWS_FFMPEG_DIGEST in environment:
        return
    executable = instance / "bin" / "ffmpeg.exe"
    try:
        attributes = executable.lstat()
        package = distribution("imageio-ffmpeg")
    except (OSError, PackageNotFoundError):
        return
    if (not executable.is_absolute() or not stat.S_ISREG(attributes.st_mode)
            or getattr(attributes, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        return
    pinned = [entry for entry in package.files or ()
              if entry.parts[:2] == ("imageio_ffmpeg", "binaries") and len(entry.parts) == 3
              and entry.name.startswith("ffmpeg-win-") and entry.suffix == ".exe"]
    if len(pinned) != 1:
        return
    entry = pinned[0]
    if entry.hash is None or entry.hash.mode != "sha256" or entry.size != attributes.st_size:
        return
    try:
        expected = base64.b64decode(entry.hash.value + "=", altchars=b"-_", validate=True)
    except (TypeError, ValueError):
        return
    if len(expected) == 32:
        environment[_WINDOWS_FFMPEG] = str(executable)
        environment[_WINDOWS_FFMPEG_DIGEST] = expected.hex()
