"""Local policy for commands already authenticated by the FFA transport."""

import os
from pathlib import Path, PureWindowsPath


class WorkError(Exception):
    def __init__(self, code, detail=""):
        super().__init__(detail or code)
        self.code = code


ADMIN_ACTIONS = {"screen.capture", "effect.play"}
SCREEN_TARGETS = {"primary", "desktop"}


def share_region(spec):
    value = spec.get("share_region")
    if (not isinstance(value, list) or len(value) != 4
            or any(type(part) is not int for part in value)
            or value[0] < 0 or value[1] < 0 or value[2] <= 0 or value[3] <= 0):
        raise WorkError("permission_denied", "a fixed share-safe capture region is required")
    return tuple(value)


def authorize(config, action, params, role):
    if role not in {"owner", "global_admin"}:
        raise WorkError("permission_denied")
    if role == "global_admin":
        if action not in ADMIN_ACTIONS:
            raise WorkError("permission_denied")
        if action == "effect.play" and params.get("target", "primary") != "primary":
            raise WorkError("permission_denied")
        if action == "screen.capture":
            targets = config.get("windows", {})
            target = params.get("target")
            if not isinstance(target, str) or target in SCREEN_TARGETS:
                raise WorkError("permission_denied")
            spec = targets.get(target)
            if not isinstance(spec, dict) or spec.get("share_safe") is not True:
                raise WorkError("permission_denied")
            share_region(spec)


def reparse(path):
    marker = getattr(path.lstat(), "st_file_attributes", 0) & 0x400
    return path.is_symlink() or marker != 0


def rooted(config, alias, relative="", *, missing=False):
    if not isinstance(alias, str) or alias not in config.get("roots", {}):
        raise WorkError("permission_denied", "unknown folder")
    if not isinstance(relative, str) or len(relative) > 1024:
        raise WorkError("invalid_argument")
    root = Path(config["roots"][alias])
    if not root.is_absolute() or reparse(root) or not root.is_dir():
        raise WorkError("target_changed")
    wp = PureWindowsPath(relative)
    if wp.anchor or any(part in {".", ".."} or ":" in part or part.endswith((" ", ".")) or
                        PureWindowsPath(part).is_reserved() for part in wp.parts):
        raise WorkError("permission_denied")
    item = root
    for index, part in enumerate(wp.parts):
        item = item / part
        try:
            if reparse(item):
                raise WorkError("permission_denied", "linked paths are outside the contract")
        except FileNotFoundError:
            if not missing or index != len(wp.parts) - 1:
                raise WorkError("target_missing") from None
    return root.resolve(strict=True), item


def positive_int(value, maximum):
    if type(value) is not int or not 0 < value <= maximum:
        raise WorkError("invalid_argument")
    return value
