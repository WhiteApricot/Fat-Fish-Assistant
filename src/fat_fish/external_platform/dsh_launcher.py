"""Opt-in boundary for a pinned, externally isolated DSH launcher."""

from contextlib import asynccontextmanager
import hashlib
import hmac
import os
from pathlib import Path
import re
import sys
import tempfile

from fat_fish.external_platform.dsh_evidence import DshEvidenceSummarizer
from fat_fish.external_platform.dsh_stdio import DshStdio


class DshLauncher:
    def __init__(self, executable, digest, *, model_key=None, scratch_root=None):
        self.executable = Path(executable)
        self.digest = digest
        self.model_key = model_key
        self.scratch_root = Path(scratch_root) if scratch_root is not None else None
        if self.scratch_root is not None and not self.scratch_root.is_absolute():
            raise ValueError("DSH scratch root must be absolute")
        if (not self.executable.is_absolute() or not isinstance(digest, str)
                or not re.fullmatch(r"[0-9a-f]{64}", digest)):
            raise ValueError("DSH launcher requires an absolute path and pinned SHA256")

    @asynccontextmanager
    async def open(self, scope):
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
            if self.model_key:
                env["DEEPSEEK_API_KEY"] = self.model_key
            argv = [str(path), str(root), str(patch), scope.session_id]
            async with DshStdio(argv, cwd=cwd, env=env) as transport:
                yield transport, cwd


def configured_dsh(*, scratch_root):
    """Only audited Linux launchers are eligible for this configured entry point."""
    if not sys.platform.startswith("linux"):
        return None
    launcher = os.getenv("FFA_DSH_READONLY_LAUNCHER")
    digest = os.getenv("FFA_DSH_READONLY_LAUNCHER_SHA256")
    if not launcher and not digest:
        return None
    if not launcher or not digest:
        raise ValueError("Incomplete DSH launcher configuration")
    model = os.getenv("FFA_DSH_MODEL", "deepseek-v4-flash")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", model):
        raise ValueError("Invalid DSH model identifier")
    key = os.getenv("FFA_DSH_MODEL_API_KEY")
    runtime = DshLauncher(launcher, digest, model_key=key, scratch_root=scratch_root)
    return DshEvidenceSummarizer(runtime.open, model=model)
