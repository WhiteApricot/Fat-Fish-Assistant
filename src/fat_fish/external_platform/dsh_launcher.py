"""Opt-in boundary for a pinned, externally isolated DSH launcher."""

from contextlib import AsyncExitStack, asynccontextmanager
from functools import partial
import hashlib
import hmac
import os
from pathlib import Path
import re
import sys
import tempfile

from fat_fish.external_platform.dsh_evidence import DshEvidenceSummarizer
from fat_fish.external_platform.dsh_evidence_broker import write_tool_overlay
from fat_fish.external_platform.dsh_runtime_profile import profile_settings
from fat_fish.external_platform.dsh_sessions import DshReadSessions, SessionScope
from fat_fish.external_platform.dsh_stdio import DshStdio
from fat_fish.model_config import DEFAULT_CHAT_MODEL


class DshLauncher:
    def __init__(self, executable, digest, *, model_key=None, scratch_root=None, rpc_timeout=25):
        self.executable = Path(executable)
        self.digest = digest
        self.model_key = model_key
        self.rpc_timeout = rpc_timeout
        self.scratch_root = Path(scratch_root) if scratch_root is not None else None
        if self.scratch_root is not None and not self.scratch_root.is_absolute():
            raise ValueError("DSH scratch root must be absolute")
        if (not self.executable.is_absolute() or not isinstance(digest, str)
                or not re.fullmatch(r"[0-9a-f]{64}", digest)):
            raise ValueError("DSH launcher requires an absolute path and pinned SHA256")

    @asynccontextmanager
    async def open(self, scope, *, evidence=None, readiness_timeout=None):
        if readiness_timeout is not None and evidence is not None:
            raise ValueError("DSH readiness cannot receive task evidence")
        path = self.executable.resolve(strict=True)
        with path.open("rb") as stream:
            actual = hashlib.file_digest(stream, "sha256").hexdigest()
        if not hmac.compare_digest(actual, self.digest):
            raise ValueError("DSH launcher integrity mismatch")
        patch = Path(__file__).with_name("dsh_readonly.patch.yml").resolve()
        with tempfile.TemporaryDirectory(prefix="ffa-dsh-", dir=self.scratch_root) as folder:
            root = Path(folder)
            cwd = root / "work"
            home = root / "home"
            cwd.mkdir()
            home.mkdir()
            env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "DSH_HOME": str(home), "LANG": "C.UTF-8"}
            if self.model_key and readiness_timeout is None:
                env["DEEPSEEK_API_KEY"] = self.model_key
            async with AsyncExitStack() as stack:
                reverse = None
                if evidence is not None:
                    socket_path = await stack.enter_async_context(evidence.open(root))
                    patch = write_tool_overlay(patch, root, socket_path)
                    reverse = lambda frame: evidence.approve(frame, scope)
                argv = [str(path), str(root), str(patch), scope.session_id]
                timeout = self.rpc_timeout if readiness_timeout is None else readiness_timeout
                transport = await stack.enter_async_context(DshStdio(argv, cwd=cwd, env=env, timeout=timeout, reverse=reverse))
                yield transport, cwd

    async def prepare(self, budget, *, model):
        """Verify SDK readiness without opening a session or passing a model credential."""
        scope = SessionScope("ffa", "system", "runtime", "startup")

        async def deny_turn(_):
            return False

        async with self.open(scope, readiness_timeout=budget) as (transport, cwd):
            sessions = DshReadSessions(transport, authorize=deny_turn)
            await sessions.initialize(cwd=str(cwd), model=model)
            await transport.shutdown()
        return True


def configured_dsh(*, scratch_root, public_voice=None):
    """Load an audited platform-specific isolated SDK."""
    environment_override = (os.getenv("FFA_DSH_READONLY_LAUNCHER")
                            or os.getenv("FFA_DSH_READONLY_LAUNCHER_SHA256")
                            or (sys.platform == "win32" and (os.getenv("FFA_DSH_WSL_DISTRO")
                                                            or os.getenv("FFA_DSH_WINDOWS_ASAR_SHA256"))))
    get = os.getenv if environment_override else profile_settings(scratch_root, sys.platform).get
    distro = get("FFA_DSH_WSL_DISTRO") if sys.platform == "win32" else None
    windows_digest = get("FFA_DSH_WINDOWS_ASAR_SHA256") if sys.platform == "win32" else None
    if not sys.platform.startswith("linux") and not distro and not windows_digest:
        return None
    launcher = get("FFA_DSH_READONLY_LAUNCHER")
    digest = get("FFA_DSH_READONLY_LAUNCHER_SHA256")
    if not launcher and not digest and not distro:
        return None
    if not launcher or not digest:
        raise ValueError("Incomplete DSH launcher configuration")
    model = get("FFA_DSH_MODEL", DEFAULT_CHAT_MODEL)
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", model):
        raise ValueError("Invalid DSH model identifier")
    key = get("FFA_DSH_MODEL_API_KEY")
    budget = get("FFA_DSH_SLICE_SECONDS", "18")
    if not re.fullmatch(r"[0-9]{2}", budget) or not 18 <= int(budget) <= 40:
        raise ValueError("DSH slice budget must be between 18 and 40 seconds")
    timeout = int(budget)
    scoped = get("FFA_DSH_SCOPED_EVIDENCE", "0")
    if scoped not in {"0", "1"}:
        raise ValueError("Invalid DSH scoped evidence setting")
    wsl_timing = None
    if windows_digest:
        from fat_fish.external_platform.dsh_model_broker import MODELS
        from fat_fish.external_platform.dsh_windows import DshWindowsLauncher

        if distro or scoped == "1" or model not in MODELS:
            raise ValueError("Native Windows DSH requires only the official text model")
        runtime = DshWindowsLauncher(launcher, digest, windows_digest, model_key=key, rpc_timeout=timeout)
    elif distro:
        from fat_fish.external_platform.dsh_wsl import DshWslLauncher

        if scoped == "1":
            raise ValueError("WSL DSH requires public prompt evidence")
        cold = get("FFA_DSH_WSL_COLD_SECONDS", "115")
        if not re.fullmatch(r"[0-9]{2,3}", cold):
            raise ValueError("Invalid Windows DSH cold budget")
        runtime = DshWslLauncher(distro, get("FFA_DSH_WSL_UID", ""), launcher, digest,
                                 model_key=key, scratch_root=scratch_root, rpc_timeout=timeout, cold_timeout=int(cold))
        wsl_timing = runtime.timing
    else:
        runtime = DshLauncher(launcher, digest, model_key=key, scratch_root=scratch_root, rpc_timeout=timeout)
    return DshEvidenceSummarizer(runtime.open, model=model, scoped_evidence=scoped == "1", timeout=timeout,
                                 prepare_runtime=partial(runtime.prepare, model=model), wsl_timing=wsl_timing,
                                 public_voice=public_voice, relay_model=windows_digest is not None)
