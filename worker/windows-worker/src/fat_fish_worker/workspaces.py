"""Apply a previously authorized exact patch to an unchanged, registered Git worktree."""
import asyncio
import hashlib
import os
from pathlib import Path
import re

from .policy import WorkError
from .scripts import run_process


PATCH_LIMIT = 8 * 1024 * 1024


def git_environment():
    environment = {
        k: v for k, v in os.environ.items()
        if k.upper() in {"SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERPROFILE", "LOCALAPPDATA"}
    }
    environment.update(GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1", GIT_OPTIONAL_LOCKS="0",
                       GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_LFS_SKIP_SMUDGE="1")
    return environment


async def _git(executable, workspace, *args, patch=None, error="workspace_apply_failed", work_tree=None,
               limit=PATCH_LIMIT):
    argv = [str(executable), "-c", "core.fsmonitor=false", "-c", f"core.hooksPath={os.devnull}",
            "-c", "core.autocrlf=false", "-c", "protocol.allow=never", "-c", "protocol.file.allow=always",
            "-C", str(workspace)]
    if work_tree is not None:
        argv.extend(["--git-dir", str(workspace / ".git"), "--work-tree", str(work_tree)])
    result = await run_process([*argv, *args], cwd=workspace, env=git_environment(),
                               process_input=patch, output_bytes=limit + 1)
    if result["returncode"] or len(result["stdout"]) > limit:
        raise WorkError(error)
    return result["stdout"]


def registered_workspace(config, alias):
    roots = config.get("workspaces", {})
    if not isinstance(alias, str) or alias not in roots or not config.get("git"):
        raise WorkError("permission_denied")
    root = roots[alias]
    if isinstance(root, dict):
        root = root.get("root") or root.get("path")
    if not isinstance(root, str):
        raise WorkError("invalid_configuration")
    executable, workspace = Path(config["git"]), Path(root)
    if not all(path.is_absolute() for path in (executable, workspace)):
        raise WorkError("invalid_configuration")
    return executable, workspace.resolve(strict=True)


def edit_approval_mode(config, alias):
    registration = config.get("workspaces", {}).get(alias)
    mode = registration.get("approval_mode", "review") if isinstance(registration, dict) else "review"
    if mode not in ("review", "full"):
        raise WorkError("invalid_configuration")
    return mode


async def clean_base(executable, workspace):
    root = await _git(executable, workspace, "rev-parse", "--show-toplevel")
    top = Path(os.fsdecode(root.strip()))
    base = (await _git(executable, workspace, "rev-parse", "HEAD")).strip().decode("ascii")
    if (top.resolve() != workspace or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", base)
            or await _git(executable, workspace, "status", "--porcelain=v1", "--untracked-files=all")):
        raise WorkError("target_changed")
    return base


async def apply(config, params, ctx):
    if set(params) != {"workspace_id", "artifact_id", "base_commit", "sha256"}:
        raise WorkError("invalid_argument")
    alias = params["workspace_id"]
    executable, workspace = registered_workspace(config, alias)
    base, digest = params["base_commit"], params["sha256"]
    if (not isinstance(base, str) or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", base)
            or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
        raise WorkError("invalid_argument")
    if not ctx.live():
        raise WorkError("permission_denied")
    source = ctx.runtime.artifacts.path(params["artifact_id"])
    with source.open("rb") as stream:
        patch = stream.read(PATCH_LIMIT + 1)
    if not 0 < len(patch) <= PATCH_LIMIT or hashlib.sha256(patch).hexdigest() != digest:
        raise WorkError("target_changed")

    async def unchanged():
        if await clean_base(executable, workspace) != base:
            raise WorkError("target_changed")

    await unchanged()
    await _git(executable, workspace, "apply", "--check", "--whitespace=nowarn", "-", patch=patch)
    await unchanged()
    if not ctx.live():
        raise WorkError("permission_denied")
    try:
        await _git(executable, workspace, "apply", "--whitespace=nowarn", "-", patch=patch)
    except asyncio.CancelledError:
        raise WorkError("outcome_unknown") from None
    return {"workspace_id": alias, "base_commit": base, "sha256": digest, "applied": True}
