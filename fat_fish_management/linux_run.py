"""Start a Linux FFA instance from a systemd-delegated service subgroup."""

import argparse
import os
from pathlib import Path
import re
import sys

from fat_fish_management.dependencies import verify_linux_core_host

_REQUIRED = frozenset({"cpu", "memory", "pids"})


def configure_tool_budget(unit, *, mount=Path("/sys/fs/cgroup"), membership=Path("/proc/self/cgroup")):
    if not re.fullmatch(r"[A-Za-z0-9_.@-]{1,100}\.service", unit):
        raise ValueError("Expected the current systemd service name")
    mount = mount.resolve(strict=True)
    paths = [line[3:] for line in membership.read_text().splitlines() if line.startswith("0::/")]
    if len(paths) != 1:
        raise OSError("cgroup v2 membership unavailable")
    host = (mount / paths[0].lstrip("/")).resolve(strict=True)
    root = host.parent
    if root == mount or not root.is_relative_to(mount) or root.name != unit or host.name != "ffa-host":
        raise PermissionError("The process is outside the expected delegated service subgroup")
    if (root / "cgroup.procs").read_text().strip():
        raise OSError("Delegated service root contains an unexpected process")
    if not _REQUIRED.issubset((root / "cgroup.controllers").read_text().split()):
        raise OSError("The service has not delegated CPU, memory and PID controllers")
    (root / "cgroup.subtree_control").write_text("+cpu +memory +pids")
    tools = root / "ffa-tools"
    tools.mkdir(exist_ok=True)
    if tools.is_symlink() or tools.resolve(strict=True) != tools:
        raise PermissionError("Invalid FFA tool subgroup")
    (tools / "memory.max").write_text(str(768 * 1024**2))
    (tools / "cpu.max").write_text("100000 100000")
    (tools / "pids.max").write_text("80")
    (tools / "cgroup.subtree_control").write_text("+cpu +memory +pids")
    return tools


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instance", type=Path, required=True)
    parser.add_argument("--unit", required=True)
    args = parser.parse_args()
    verify_linux_core_host()
    tools = configure_tool_budget(args.unit)
    os.environ["FFA_EXTERNAL_CGROUP"] = str(tools)
    worker = Path(__file__).with_name("run_chat.py")
    os.execv(sys.executable, [sys.executable, "-B", str(worker), "--instance", str(args.instance.resolve()), "--linux-service"])


if __name__ == "__main__":
    main()
