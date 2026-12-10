"""Track the OS containment that must drain before a crashed lease can be reused."""

from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
import os
from pathlib import Path
import re
import sys

_recorder = ContextVar("external_read_process_recorder", default=None)


@contextmanager
def track_processes(record):
    token = _recorder.set(record)
    try:
        yield
    finally:
        _recorder.reset(token)


def record_guard(kind, address):
    recorder = _recorder.get()
    if recorder is not None:
        recorder(kind, address)
        return True
    return False


def _linux_start(pid):
    data = Path(f"/proc/{pid}/stat").read_bytes()
    fields = data.rsplit(b") ", 1)[-1].split()
    if len(fields) <= 19:
        raise ValueError("Process start ticks unavailable")
    return int(fields[19])


def _windows_start(pid):
    import psutil

    try:
        return psutil.Process(pid).create_time()
    except psutil.NoSuchProcess:
        raise FileNotFoundError(pid) from None
    except psutil.AccessDenied:
        raise PermissionError(pid) from None


def worker_identity():
    """Return local OS evidence, or leave automatic recovery disabled."""
    try:
        if sys.platform.startswith("linux"):
            machine = Path("/etc/machine-id").read_text().strip()
            boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            namespace = [os.readlink("/proc/self/ns/pid"), os.readlink("/proc/self/ns/cgroup"), os.geteuid()]
            if not re.fullmatch(r"[0-9a-f]{32}", machine) or not re.fullmatch(r"[0-9a-f-]{36}", boot):
                return None
            platform = "linux"
        elif os.name == "nt":
            import winreg

            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography",
                                access=winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as handle:
                machine, _ = winreg.QueryValueEx(handle, "MachineGuid")
            if not re.fullmatch(r"[0-9a-fA-F-]{36}", machine):
                return None
            platform, boot, namespace = "windows", None, None
        else:
            return None
        pid = os.getpid()
        started = _linux_start(pid) if platform == "linux" else _windows_start(pid)
        return {"platform": platform, "machine": sha256(machine.encode()).hexdigest(), "boot": boot,
                "namespace": namespace, "pid": pid, "started": started}
    except (ImportError, OSError, ValueError, AttributeError):
        return None


def prior_stopped(prior, guards, current):
    if not prior or not current or any(prior.get(key) != current.get(key) for key in ("platform", "machine")):
        return False
    if current["platform"] == "linux" and prior.get("boot") and prior["boot"] != current.get("boot"):
        # The previous execution cannot survive a reboot of this same machine.
        return True
    if prior.get("namespace") != current.get("namespace"):
        return False
    if type(prior.get("pid")) is not int or prior["pid"] < 1 or type(prior.get("started")) not in {int, float}:
        return False
    lookup = _linux_start if current["platform"] == "linux" else _windows_start
    try:
        observed = lookup(prior["pid"])
    except FileNotFoundError:
        pass
    except (ImportError, OSError, ValueError):
        return False
    else:
        if observed == prior["started"]:
            return False

    for kind, address in guards:
        if kind == "windows_job" and current["platform"] == "windows":
            from fat_fish.external_platform.windows_job import WindowsJob

            WindowsJob.clean_previous(address)
        elif kind == "wsl_dsh" and current["platform"] == "windows":
            from fat_fish.external_platform.dsh_wsl import stop_guest

            stop_guest(address)
        elif kind == "linux_cgroup" and current["platform"] == "linux":
            from fat_fish.external_platform.linux_tool_group import LinuxToolGroup

            LinuxToolGroup.clean_previous(address)
        else:
            # A standalone process group does not prove that its descendants stayed contained.
            return False
    return True
