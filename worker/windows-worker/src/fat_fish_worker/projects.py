"""Resolve project aliases on each request without mutating engine permissions."""

import json
import os
from pathlib import Path
import re
from uuid import uuid4

from .policy import WorkError, reparse


def directory(value):
    try:
        path = Path(value)
        return path.resolve(strict=True) if path.is_absolute() and path.is_dir() and not reparse(path) else None
    except (TypeError, ValueError, OSError, RuntimeError):
        return None


def _static(config):
    engines = config.get("engines", {})
    roots = {}
    for engine in ("codex", "dsh"):
        options = engines.get(engine, {})
        if isinstance(options, dict) and options.get("enabled") is True:
            roots.update(options.get("workspaces", {}))
    roots.update(config.get("roots", {}))
    for key, ws in config.get("workspaces", {}).items():
        roots[key] = (ws.get("root") or ws.get("path")) if isinstance(ws, dict) else ws
    roots.update(config.get("project_search", {}).get("projects", {}))
    return roots


def _load(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def configured(config, state):
    path = state / "project-aliases.json"
    saved = _load(path)
    roots = {**saved.get("projects", {}), **_static(config)}
    execution = {**config, "scripts": {**saved.get("scripts", {}), **config.get("scripts", {})}}
    return execution, config.get("project_search", {}), {
        key: root for key, value in roots.items() if (root := directory(value))
    }, path


def remembered_directory(config, state, alias):
    value = _load(state / "project-aliases.json").get("projects", {}).get(alias)
    root = directory(value)
    if root is None or root != Path(value):
        return None
    static = _static(config)
    if alias in static and directory(static[alias]) != root:
        return None
    return root


def remember(path, kind, alias, value, *, config=None):
    existing = _load(path)
    if kind == "projects":
        root = directory(value)
        if not root or not alias.strip() or len(alias) > 260 or any(ord(ch) < 32 for ch in alias):
            raise WorkError("invalid_argument")
        static = _static(config or {})
        if alias in static and directory(static[alias]) != root:
            raise WorkError("permission_denied")
        value = str(root)
    existing.setdefault(kind, {})[alias] = value
    write_settings(path, existing)


def write_settings(path, existing):
    draft = path.with_name(f"project-aliases-{uuid4().hex}.tmp")
    try:
        draft.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8")
        draft.replace(path)
    finally:
        draft.unlink(missing_ok=True)


def read_scope(root):
    """Bound the automatic DSH tool schema. ProjectTools rechecks each actual read."""
    allowed = {".py", ".js", ".ts", ".tsx", ".jsx", ".md", ".txt", ".rst", ".c", ".cpp", ".h",
               ".java", ".rs", ".go", ".cs", ".r", ".jl", ".ps1", ".sh", ".lua", ".html", ".css"}
    ignored = {"venv", "node_modules", "__pycache__", "dist", "build", "target"}
    sensitive = re.compile(r"password|secret|credential|token|api[-_]?key|private[-_]?key", re.I)
    files = []
    budget = 2048
    for folder, dirs, names in os.walk(root):
        folder = Path(folder)
        budget -= 1 + len(dirs)
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d.lower() not in ignored
                         and not sensitive.search(d) and not reparse(folder / d)) if (
            budget > 0 and len(folder.relative_to(root).parts) < 6) else []
        for name in sorted(names):
            budget -= 1
            if budget < 0:
                return {"read_files": files}
            item = folder / name
            relative = item.relative_to(root).as_posix()
            if (name.startswith(".") or item.suffix.lower() not in allowed or sensitive.search(name)
                    or len(relative) > 240 or any(ord(ch) < 32 for ch in relative)):
                continue
            try:
                info = item.lstat()
                if not reparse(item) and item.is_file() and info.st_nlink == 1 and info.st_size <= 32768:
                    files.append(relative)
            except OSError:
                continue
            if len(files) == 64:
                return {"read_files": files}
    return {"read_files": files}
