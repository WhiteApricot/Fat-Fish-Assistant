"""Trusted WSL service entry point. The SDK itself still runs inside bubblewrap."""

from hashlib import sha256
import fcntl
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys
import time


_UNIT = re.compile(r"ffa-dsh-[a-f0-9]{32}")
_CONTROL = Path("/run/ffa-dsh-wsl")


def _unit(name):
    if not _UNIT.fullmatch(name):
        raise ValueError("Invalid FFA DSH unit")
    return name + ".service"


def _wait_system_bus(permit, cancelled):
    # WSL can expose the private systemd socket before systemd-run --pipe can use D-Bus.
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        if cancelled.exists() or not permit.is_file():
            raise PermissionError("DSH guest permit was revoked")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(0.25)
            try:
                client.connect("/run/dbus/system_bus_socket")
            except (FileNotFoundError, ConnectionRefusedError, TimeoutError):
                pass
            else:
                return
        time.sleep(0.2)
    raise TimeoutError("DSH guest system bus unavailable")


def _control(action, name, *command):
    unit = _unit(name)
    _CONTROL.mkdir(mode=0o755, exist_ok=True)
    directory = _CONTROL.lstat()
    if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != 0 or directory.st_mode & 0o022:
        raise PermissionError("Untrusted DSH launch gate")
    permit = _CONTROL / name
    cancelled = permit.with_suffix(".cancelled")
    lock = permit.with_suffix(".lock")
    with lock.open("ab") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        if action == "launch":
            if cancelled.exists() or not command or command[0] != "/usr/bin/systemd-run":
                raise PermissionError("Revoked or invalid DSH launch")
            with permit.open("xb") as stream:
                stream.write(b"ready\n")
            permit.chmod(0o644)
        elif action == "stop":
            # Fence a launch request that registers after the Windows client exits.
            cancelled.touch()
            permit.unlink(missing_ok=True)
        else:
            raise ValueError("Unsupported DSH control action")
    if action == "launch":
        _wait_system_bus(permit, cancelled)
        os.execv(command[0], command)
    subprocess.run(["/usr/bin/systemctl", "stop", unit], capture_output=True, timeout=6)
    info = subprocess.run(
        ["/usr/bin/systemctl", "show", "-p", "LoadState", "-p", "ActiveState", "-p", "ControlGroup", unit],
        capture_output=True, text=True, timeout=3,
    )
    fields = dict(line.split("=", 1) for line in info.stdout.splitlines() if "=" in line)
    if fields.get("ActiveState") not in {"inactive", "failed"}:
        raise RuntimeError("DSH guest still active")
    group = fields.get("ControlGroup")
    if group:
        if not group.startswith("/") or len(Path(group).parts) <= 1 or ".." in Path(group).parts:
            raise ValueError("Invalid DSH guest control group")
        events = Path("/sys/fs/cgroup") / group.lstrip("/") / "cgroup.events"
        try:
            populated = dict(line.split() for line in events.read_text().splitlines()).get("populated")
        except FileNotFoundError:
            populated = "0"
        if populated != "0":
            raise RuntimeError("DSH guest children remain")
    elif fields.get("LoadState") not in {"not-found", "loaded"}:
        raise RuntimeError("DSH guest status unavailable")


def _preamble():
    # Do not buffer any subsequent JSON-RPC frame from the same pipe.
    data = bytearray()
    while len(data) < 16_384:
        char = os.read(0, 1)
        if char == b"\n":
            return json.loads(data)
        if not char:
            break
        data.extend(char)
    raise ValueError("Missing bounded DSH setup frame")


def _run(name, executable, digest, session):
    _unit(name)
    if os.geteuid() == 0 or not (_CONTROL / name).is_file():
        raise PermissionError("DSH guest must run unprivileged with a live permit")
    launcher = Path(executable)
    if (not launcher.is_absolute() or launcher.resolve(strict=True) != launcher
            or not re.fullmatch(r"[a-f0-9]{64}", digest)
            or not re.fullmatch(r"ffa-n02-[a-f0-9]{64}", session)
            or sha256(launcher.read_bytes()).hexdigest() != digest):
        raise ValueError("Unverified DSH guest launcher")
    setup = _preamble()
    patch, key = setup["patch"], setup["key"]
    if (not isinstance(patch, str) or not 1 <= len(patch.encode()) <= 12_000 or not isinstance(key, str)
            or len(key) > 256 or any(char.isspace() for char in key)):
        raise ValueError("Invalid DSH setup frame")
    scratch = Path("/run") / name
    if scratch.lstat().st_uid != os.geteuid() or scratch.is_symlink():
        raise PermissionError("Invalid DSH workspace")
    home, work = scratch / "home", scratch / "work"
    home.mkdir(mode=0o700)
    work.mkdir(mode=0o700)
    config = scratch / "read-only.yml"
    config.write_text(patch, encoding="utf-8")
    env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "DSH_HOME": str(home), "LANG": "C.UTF-8"}
    if key:
        env["DEEPSEEK_API_KEY"] = key
    if not (_CONTROL / name).is_file():
        raise PermissionError("DSH guest permit was revoked")
    os.execve(launcher, [str(launcher), str(scratch), str(config), session], env)


if __name__ == "__main__":
    try:
        action, *args = sys.argv[1:]
        if action == "run":
            _run(*args)
        else:
            _control(action, *args)
    except (OSError, RuntimeError, TimeoutError, subprocess.SubprocessError, ValueError, TypeError, KeyError):
        raise SystemExit(3) from None
