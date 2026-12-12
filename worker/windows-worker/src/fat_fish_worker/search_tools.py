"""Optional bundled tools. None means the caller must use the Python scan."""

import os
from pathlib import Path
import subprocess

from .policy import reparse

_BIN = Path(__file__).parent / "search_bin"


def _run(name, args):
    exe = _BIN / (name + ".exe")
    if os.name != "nt" or not exe.is_file():
        return None
    try:
        proc = subprocess.run([str(exe), *args], capture_output=True, timeout=5,
                              stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
        if proc.stderr or proc.returncode not in ((0, 1) if name == "rg" else (0,)):
            return None
        return [Path(s) for s in proc.stdout.decode("utf-8").split("\0") if s]
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def _unsafe(path):
    try:
        return reparse(path)
    except OSError:
        return True


def fd_walk(root, depth, budget, scan, ignored):
    if not budget[0] or not root.is_absolute():
        return None
    paths = _run("fd", ["--hidden", "--no-ignore", "--color=never", "--print0",
                        "--max-depth", str(depth + 1), "--max-results", str(budget[0]),
                        *[f"--exclude={name}/" for name in sorted(ignored)], ".", str(root)])
    if paths is None or len(paths) >= budget[0]:
        return None
    groups = {root: []}
    incomplete = False
    for path in paths:
        if not path.is_relative_to(root) or ".." in path.parts or _unsafe(path):
            return None
        if path.is_dir():
            if path.name.casefold() in ignored:
                return None
            if len(path.relative_to(root).parts) > depth:
                incomplete = True
            else:
                groups.setdefault(path, [])
        else:
            groups.setdefault(path.parent, []).append(path.name)
    if incomplete and scan is not None:
        scan["incomplete"] = True

    def rows():
        for folder in sorted(groups):
            yield folder, sorted(groups[folder])
            budget[0] -= len(groups[folder]) + 1

    return rows()


def rg_files(paths, literals):
    """Search only caller-approved UTF-8 files, never pass directories to rg."""
    paths, literals = list(paths), list(literals)
    if not literals or any(not term or "\n" in term for term in literals):
        return None
    if any(not p.is_absolute() or not p.is_file() or _unsafe(p) for p in paths):
        return None
    matched = set()
    for start in range(0, len(paths), 64):
        batch = paths[start:start + 64]
        result = _run("rg", ["--no-config", "--text", "--fixed-strings", "--ignore-case",
                             "--files-with-matches", "--null", "--color=never",
                             *[f"--regexp={term}" for term in literals], "--", *map(str, batch)])
        if result is None or not set(result).issubset(batch):
            return None
        matched.update(result)
    return matched
