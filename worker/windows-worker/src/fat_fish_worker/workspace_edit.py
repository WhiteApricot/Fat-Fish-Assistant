"""Run one approved edit against a disposable copy and export a Git patch."""

import asyncio
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
from tempfile import TemporaryDirectory

from .engines import EngineError, task_key
from .policy import WorkError, reparse
from .workspaces import _git, clean_base, registered_workspace


def _validate_tree(root, *, reference=False, fingerprint=False):
    entries = size = 0
    digest = hashlib.sha256()
    for parent, folders, files in os.walk(root, followlinks=False):
        if reference and Path(parent) == root:
            folders.remove(".git")
        folders.sort()
        for name in sorted(folders + files):
            child = Path(parent, name)
            info = child.lstat()
            if name.lower() == ".git" or reparse(child) or not (
                stat.S_ISDIR(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
            ):
                raise EngineError("unsupported_workspace_content")
            entries += 1
            if stat.S_ISREG(info.st_mode):
                size += info.st_size
            if entries > 10_000 or size > 64 * 1024 * 1024:
                raise EngineError("workspace_size_exceeded")
            if fingerprint:
                relative = child.relative_to(root).as_posix().encode("utf-8")
                digest.update(len(relative).to_bytes(4, "big") + relative)
                digest.update(b"D" if stat.S_ISDIR(info.st_mode) else b"F")
                if stat.S_ISREG(info.st_mode):
                    with child.open("rb") as stream:
                        digest.update(hashlib.file_digest(stream, "sha256").digest())
    return digest.hexdigest() if fingerprint else None


def _edit_seed(state, source, base):
    if source is None:
        return None
    folder = state / "app-workspaces" / source
    target = folder / "editable"
    manifest = folder / "copy.json"
    try:
        if any(reparse(path) for path in (folder, target, manifest)) or manifest.stat().st_size > 256:
            return None
        recorded = json.loads(manifest.read_bytes())
        if recorded.get("base") == base and target.is_dir() and _validate_tree(target, fingerprint=True) == recorded.get("sha256"):
            return target, recorded["sha256"]
    except (WorkError, OSError, ValueError, TypeError, AttributeError):
        pass
    return None


async def run_isolated_edit(config, options, workspace, alias, goal, context, state, *, runner=None, mode="background"):
    if alias not in options.get("edit_workspaces", []) or not context.live():
        raise EngineError("permission_denied")
    executable, approved = registered_workspace(config, alias)
    if approved != workspace:
        raise EngineError("permission_denied")
    if runner is None:
        from .codex import run_codex
        runner = run_codex
    base = await clean_base(executable, workspace)
    with TemporaryDirectory(prefix="edit-", dir=state) as temporary:
        sandbox = Path(temporary)
        reference, editable = sandbox / "reference", sandbox / "editable"

        async def git(cwd, *args, **kwargs):
            return await _git(executable, cwd, *args, error="workspace_edit_failed", **kwargs)

        counts = await git(workspace, "count-objects", "-v")
        sizes = [int(line.split(b": ", 1)[1]) for line in counts.splitlines()
                 if line.startswith((b"size: ", b"size-pack: ", b"size-garbage: "))]
        if (len(sizes) != 3 or sum(sizes) > 256 * 1024 or
                any(line.startswith(b"alternate:") for line in counts.splitlines())):
            raise EngineError("unsupported_workspace_content")
        object_format = "sha1" if len(base) == 40 else "sha256"
        await git(sandbox, "init", "--template=", f"--object-format={object_format}", str(reference))
        pack = await git(workspace, "pack-objects", "--stdout", "--revs", patch=(base + "\n").encode("ascii"),
                         limit=64 * 1024 * 1024)
        pack_id = pack[-len(base) // 2:].hex()
        pack_path = reference / ".git" / "objects" / "pack" / f"pack-{pack_id}.pack"
        await asyncio.to_thread(pack_path.write_bytes, pack)
        del pack
        await git(reference, "index-pack", str(pack_path))
        tracked = await git(reference, "ls-tree", "-rz", base)
        if any(row.startswith((b"120000 ", b"160000 ")) for row in tracked.split(b"\x00")):
            raise EngineError("unsupported_workspace_content")
        await git(reference, "checkout", "--detach", base)
        await asyncio.to_thread(_validate_tree, reference, reference=True)
        if mode == "app":
            handoff = state / "app-workspaces" / task_key(context)
            handoff.mkdir(parents=True, exist_ok=False)
            editable = handoff / "editable"
        source = options.get("_copy_source") if mode == "app" else None
        seed = await asyncio.to_thread(_edit_seed, state, source, base)
        await asyncio.to_thread(shutil.copytree, seed[0] if seed else reference, editable,
                                symlinks=True, ignore=shutil.ignore_patterns(".git"))
        if seed and await asyncio.to_thread(_validate_tree, editable, fingerprint=True) != seed[1]:
            raise EngineError("target_changed")
        if not context.live():
            raise EngineError("permission_denied")
        result = await runner(options, editable, goal, mode, context, state, edit=True)
        if mode == "app" and not result.can_continue:
            raise EngineError("native_app_unavailable")
        if not context.live():
            raise EngineError("permission_denied")
        fingerprint = await asyncio.to_thread(_validate_tree, editable, fingerprint=mode == "app")
        await git(reference, "add", "--all", work_tree=editable)
        patch = await git(reference, "diff", "--cached", "--binary", "--full-index", "--no-ext-diff",
                          "--no-textconv", "--no-renames", base, work_tree=editable)
        if patch:
            await git(reference, "apply", "--check", "--whitespace=nowarn", "-", patch=patch)
        if await clean_base(executable, workspace) != base:
            raise EngineError("target_changed")
        if mode == "app":
            await asyncio.to_thread((handoff / "copy.json").write_text,
                                    json.dumps({"base": base, "sha256": fingerprint}), encoding="ascii")
        if source:
            note = "本轮延续上次隔离副本中的内容。" if seed else "上次隔离副本无法继续使用，本轮已从当前基线建立新副本。"
            result = replace(result, summary=result.summary + "\n\n" + note)
    return result, base, patch
