"""Optional cgroup v2 budget for trusted Linux child processes."""

import os
from pathlib import Path
import re
import sys
from time import monotonic, sleep
from uuid import uuid4

from fat_fish.external_platform.process_fence import record_guard


_LIMITS = {
    "memory.high": str(512 * 1024**2),
    "memory.max": str(640 * 1024**2),
    "memory.swap.max": "0",
    "memory.oom.group": "1",
    "cpu.max": "100000 100000",
    "cpu.weight": "20",
    "pids.max": "64",
}

_blocked_roots = set()

_JOIN = (
    "import os, sys; "
    "open(sys.argv[1], 'w').write(str(os.getpid())); "
    "os.execvpe(sys.argv[2], sys.argv[2:], os.environ)"
)


class LinuxToolGroup:
    def __init__(self, path):
        self.path = path

    @classmethod
    def create(cls):
        configured = os.getenv("FFA_EXTERNAL_CGROUP")
        if not sys.platform.startswith("linux"):
            return None
        if not configured:
            record_guard("uncontained", "linux_process_group")
            return None
        mount = Path("/sys/fs/cgroup").resolve(strict=True)
        root = Path(configured).resolve(strict=True)
        if root == mount or not root.is_relative_to(mount) or not root.is_dir():
            raise OSError("External cgroup must be an explicitly delegated cgroup v2 subtree")
        if not set(("cpu", "memory", "pids")).issubset((root / "cgroup.subtree_control").read_text().split()):
            raise OSError("External cgroup controllers unavailable")
        if root in _blocked_roots:
            raise OSError("External cgroup teardown failed; operator recovery required")
        total_max = (root / "memory.max").read_text().strip()
        if not total_max.isdecimal() or int(total_max) <= 0:
            raise OSError("External cgroup subtree requires a total hard memory budget")
        path = root / f"ffa-tool-{uuid4().hex}"
        record_guard("linux_cgroup", str(path))
        path.mkdir()
        try:
            for name, value in _LIMITS.items():
                (path / name).write_text(value)
            if not (path / "cgroup.kill").is_file():
                raise OSError("External cgroup kill control unavailable")
        except BaseException:
            path.rmdir()
            raise
        return cls(path)

    @classmethod
    def clean_previous(cls, address):
        mount = Path("/sys/fs/cgroup").resolve(strict=True)
        configured = os.getenv("FFA_EXTERNAL_CGROUP")
        if not configured or not (mount / "cgroup.controllers").is_file():
            raise OSError("Recovery requires the configured cgroup v2 mount")
        root = Path(configured).resolve(strict=False)
        path = Path(address)
        if (root == mount or not root.is_relative_to(mount) or path.parent != root
                or not re.fullmatch(r"ffa-tool-[0-9a-f]{32}", path.name)):
            raise ValueError("Unexpected recovery cgroup")
        if path.resolve(strict=False) != path:
            raise ValueError("Recovery cgroup is not canonical")
        cls(path).close()
        _blocked_roots.discard(root)

    def command(self, argv):
        return (sys.executable, "-I", "-c", _JOIN, str(self.path / "cgroup.procs"), *argv)

    def close(self):
        try:
            self.path.stat()
        except FileNotFoundError:
            return
        try:
            (self.path / "cgroup.kill").write_text("1")
            deadline = monotonic() + 5
            while "populated 0" not in (self.path / "cgroup.events").read_text().splitlines():
                if monotonic() >= deadline:
                    raise TimeoutError("External cgroup did not empty")
                sleep(.025)
            self.path.rmdir()
        except OSError:
            _blocked_roots.add(self.path.parent)
            raise
