"""Offline integration check for the pinned decoder in a delegated user service."""
import ctypes
import errno
import os
from pathlib import Path
import runpy
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory

from fat_fish.external_platform import bili_media as media
from fat_fish_management.linux_run import configure_tool_budget


def deny_probe(launcher, ffmpeg, scratch, outside):
    # Check kernel denials directly in a disposable child. No network requests.
    module = runpy.run_path(str(launcher))
    lib = ctypes.CDLL("libseccomp.so.2")
    module["restrict_files"](ffmpeg, scratch)
    module["restrict_calls"](lib)
    for operation in (outside.read_bytes, lambda: outside.write_bytes(b"rejected"), socket.socket):
        try:
            operation()
        except PermissionError as exc:
            if exc.errno not in (errno.EACCES, errno.EPERM):
                raise
        else:
            raise AssertionError("Expected a kernel denial")


def main():
    if sys.flags.optimize:
        raise RuntimeError("Run checks without optimization")
    os.environ["FFA_EXTERNAL_CGROUP"] = str(configure_tool_budget(sys.argv[1]))
    launcher, ffmpeg = (media._pinned_path(name) for name in ("FFA_BILI_MEDIA_LAUNCHER", "FFA_BILI_MEDIA_FFMPEG"))
    assert media.media_tools_configured()
    with TemporaryDirectory(dir=Path.cwd()) as private:
        outside = Path(private) / "sentinel"
        outside.write_bytes(b"sentinel")
        with TemporaryDirectory(prefix="ffa-bili-media-", dir=private) as folder:
            scratch = Path(folder)
            pid = os.fork()
            if pid == 0:
                try:
                    deny_probe(launcher, ffmpeg, scratch, outside)
                except BaseException:
                    os._exit(1)
                os._exit(0)
            assert os.waitpid(pid, 0)[1] == 0 and outside.read_bytes() == b"sentinel"
            env = {"FFA_BILI_MEDIA_SCRATCH": folder, "FFA_BILI_MEDIA_FFMPEG": str(ffmpeg)}
            source = scratch / "synthetic.mp4"
            subprocess.run([launcher, "-v", "error", "-f", "lavfi", "-i", "testsrc2=duration=2:size=320x240",
                            "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-c:v", "mpeg4", "-c:a", "aac",
                            "-threads", "1", source], env=env, cwd=scratch, check=True, timeout=8)
            _, commands = media.frame_commands(2)
            frames = media.decode_media(launcher, source, folder, env, commands)
            sheet = media.make_storyboard(frames)
            pcm = media.extract_audio_pcm(launcher, source, folder, env)
            signal = media._audio_signal(pcm)
            assert 1.9 < signal["covered_seconds"] < 2.1 and signal["rms_dbfs"] is not None
            print("PASS filesystem and socket denials, frames", len(frames), "sheet", len(sheet), "PCM", len(pcm))


if __name__ == "__main__":
    main()
