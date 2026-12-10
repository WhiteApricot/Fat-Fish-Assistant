"""Run the audited DSH launcher in a task-local systemd unit under WSL."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tempfile
from uuid import uuid4

from fat_fish.external_platform.dsh_sessions import DshReadSessions, SessionScope
from fat_fish.external_platform.dsh_stdio import DshStdio
from fat_fish.external_platform.process_fence import record_guard
from fat_fish.external_platform.process_priority import ProcessCleanupUnconfirmed


_WORKER = Path(__file__).with_name("dsh_wsl_worker.py")
_DISTRO = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_UNIT = re.compile(r"ffa-dsh-[a-f0-9]{32}")
_CONTROL_TIMEOUT = 42
MAX_WSL_COLD_START_SECONDS = 115


@dataclass(frozen=True)
class DshWslTiming:
    cold: int
    warm: int
    shutdown = 8
    # Windows Job wait, stream drain, separate guest stop and settlement margin.
    cleanup_reserve = _CONTROL_TIMEOUT + 13

    def __post_init__(self):
        if not (type(self.cold) is int and 90 <= self.cold <= MAX_WSL_COLD_START_SECONDS
                and type(self.warm) is int and 18 <= self.warm <= 40):
            raise ValueError("Invalid Windows DSH cold or warm budget")

    @property
    def readiness(self):
        return self.cold + self.shutdown

    @property
    def slice(self):
        return self.readiness + self.warm + 5


def _wsl(distro):
    if not isinstance(distro, str) or not _DISTRO.fullmatch(distro):
        raise ValueError("Invalid DSH WSL distribution")
    windows = Path(os.environ["SystemRoot"])
    client = windows / "System32" / "wsl.exe"
    if not client.is_absolute() or not client.is_file():
        raise ValueError("Windows WSL client unavailable")
    return [str(client), "--distribution", distro, "--user", "root", "--exec"]


def _environment():
    base = ("SystemRoot", "WINDIR", "COMSPEC", "TEMP", "TMP", "USERPROFILE",
            "LOCALAPPDATA", "APPDATA", "ProgramData", "ProgramFiles")
    return {key: os.environ[key] for key in base if key in os.environ}


def _control(distro, name):
    if not _UNIT.fullmatch(name):
        raise ValueError("Invalid DSH guest control operation")
    args = [*_wsl(distro), "/usr/bin/python3", "-IS", "-c",
            _WORKER.read_text(encoding="utf-8"), "stop", name]
    try:
        result = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, env=_environment(),
                                creationflags=subprocess.CREATE_NO_WINDOW, timeout=_CONTROL_TIMEOUT, check=False)
    except subprocess.TimeoutExpired:
        raise TimeoutError("DSH guest control timed out") from None
    if result.returncode:
        raise OSError("DSH guest control failed")


def stop_guest(address):
    distro, name = json.loads(address)
    _control(distro, name)


async def _close_guest(address):
    cleanup = asyncio.create_task(asyncio.to_thread(stop_guest, address))
    interrupted = False
    try:
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                interrupted = True
        cleanup.result()
    except (OSError, ValueError, asyncio.CancelledError) as error:
        raise ProcessCleanupUnconfirmed("DSH WSL task could not be cleaned up") from error
    if interrupted:
        raise asyncio.CancelledError


class DshWslLauncher:
    def __init__(self, distro, uid, executable, digest, *, model_key, scratch_root, rpc_timeout,
                 cold_timeout=MAX_WSL_COLD_START_SECONDS):
        binary = PurePosixPath(executable)
        if (not _DISTRO.fullmatch(distro) or not re.fullmatch(r"[1-9][0-9]{0,5}", uid)
                or not binary.is_absolute() or ".." in binary.parts
                or not re.fullmatch(r"[a-f0-9]{64}", digest)):
            raise ValueError("Invalid DSH WSL configuration")
        _wsl(distro)
        self.distro, self.uid = distro, uid
        self.executable, self.digest = str(binary), digest
        self.key = model_key
        self.scratch_root = scratch_root
        self.timing = DshWslTiming(cold_timeout, rpc_timeout)
        self._ready = False

    @asynccontextmanager
    async def open(self, scope, *, evidence=None, readiness_timeout=None):
        if evidence is not None:
            raise ValueError("WSL DSH accepts public prompt evidence only")
        if readiness_timeout is None and not self._ready:
            raise ValueError("WSL DSH readiness has not been verified")
        name = "ffa-dsh-" + uuid4().hex
        address = json.dumps([self.distro, name])
        timeout = self.timing.cold
        if readiness_timeout is not None:
            timeout = min(timeout, readiness_timeout - self.timing.shutdown)
        if timeout <= 0:
            raise TimeoutError("DSH readiness lease is too short to start the guest")
        guest_limit = int(timeout) + self.timing.shutdown + (self.timing.warm if readiness_timeout is None else 0)
        patch = Path(__file__).with_name("dsh_readonly.patch.yml").read_text(encoding="utf-8")
        preamble = (json.dumps({"patch": patch, "key": "" if readiness_timeout is not None else self.key or ""})
                    + "\n").encode("utf-8")
        worker = _WORKER.read_text(encoding="utf-8")
        args = [*_wsl(self.distro), "/usr/bin/python3", "-IS", "-c", worker, "launch", name,
                "/usr/bin/systemd-run", "--system", "--quiet", "--wait", "--pipe", "--collect",
                "--unit=" + name, "--uid=" + self.uid, "-p", "RuntimeDirectory=" + name,
                "-p", "RuntimeDirectoryMode=0700", "-p", "UMask=0077", "-p", "KillMode=control-group",
                "-p", "NoNewPrivileges=yes",
                "-p", "TimeoutStopSec=4s", "-p", f"RuntimeMaxSec={guest_limit}s",
                "-p", "MemoryMax=1500M", "-p", "CPUQuota=125%", "-p", "TasksMax=128",
                "/usr/bin/python3", "-IS", "-c", worker,
                "run", name, self.executable, self.digest, scope.session_id]
        await asyncio.to_thread(record_guard, "wsl_dsh", address)
        try:
            with tempfile.TemporaryDirectory(prefix="ffa-dsh-wsl-", dir=self.scratch_root) as work:
                async with DshStdio(args, cwd=work, env=_environment(), timeout=self.timing.warm,
                                    initialize_timeout=timeout, shutdown_timeout=self.timing.shutdown,
                                    preamble=preamble) as transport:
                    yield transport, f"/run/{name}/work"
        finally:
            await _close_guest(address)

    async def prepare(self, budget, *, model):
        self._ready = False
        scope = SessionScope("ffa", "system", "runtime", "startup")

        async def deny_turn(_):
            return False

        async with self.open(scope, readiness_timeout=budget) as (transport, cwd):
            sessions = DshReadSessions(transport, authorize=deny_turn)
            await sessions.initialize(cwd=cwd, model=model)
            await transport.shutdown()
        self._ready = True
        return True
