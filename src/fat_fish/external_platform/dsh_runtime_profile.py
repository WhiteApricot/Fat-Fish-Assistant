"""Load an explicitly enabled, instance-local DSH runtime profile."""

import json
from pathlib import Path
import re
import stat


PROFILE_NAME = "ffa-dsh-runtime.json"
_FIELDS = {
    "launcher": ("FFA_DSH_READONLY_LAUNCHER", str),
    "sha256": ("FFA_DSH_READONLY_LAUNCHER_SHA256", str),
    "asar_sha256": ("FFA_DSH_WINDOWS_ASAR_SHA256", str),
    "model": ("FFA_DSH_MODEL", str),
    "slice_seconds": ("FFA_DSH_SLICE_SECONDS", int),
    "wsl_distro": ("FFA_DSH_WSL_DISTRO", str),
    "wsl_uid": ("FFA_DSH_WSL_UID", int),
    "cold_seconds": ("FFA_DSH_WSL_COLD_SECONDS", int),
}
_WSL_FIELDS = {"wsl_distro", "wsl_uid", "cold_seconds"}


def _read_regular(path, limit):
    attributes = path.lstat()
    if not stat.S_ISREG(attributes.st_mode) or attributes.st_size > limit:
        raise ValueError("Invalid DSH profile file")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Invalid DSH profile file")
    return data.decode("utf-8-sig")


def profile_settings(scratch_root, platform):
    if scratch_root is None:
        return {}
    root = Path(scratch_root)
    try:
        data = json.loads(_read_regular(root / PROFILE_NAME, 4096))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise ValueError("Invalid instance DSH runtime profile") from None
    if (not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1
            or type(data.get("enabled")) is not bool
            or data.keys() - (_FIELDS.keys() | {"version", "enabled", "runtime", "use_instance_deepseek_key",
                                                "scoped_evidence"})):
        raise ValueError("Invalid instance DSH runtime profile")
    if not data["enabled"]:
        return {}
    mode = data.get("runtime")
    if mode == "wsl":
        if platform != "win32" or not {"wsl_distro", "wsl_uid"} <= data.keys() or "asar_sha256" in data:
            raise ValueError("WSL DSH profile is incompatible with this host")
    elif mode == "linux":
        if not platform.startswith("linux") or data.keys() & (_WSL_FIELDS | {"asar_sha256"}):
            raise ValueError("Linux DSH profile is incompatible with this host")
    elif mode == "windows":
        if platform != "win32" or data.keys() & _WSL_FIELDS or "asar_sha256" not in data:
            raise ValueError("Native Windows DSH profile is incompatible with this host")
    else:
        raise ValueError("Invalid DSH runtime mode")
    if not all(isinstance(data.get(name), str) and data[name] for name in ("launcher", "sha256")):
        raise ValueError("DSH profile requires a pinned launcher")
    settings = {}
    for name, (env_key, value_type) in _FIELDS.items():
        if name not in data:
            continue
        value = data[name]
        if type(value) is not value_type or not value:
            raise ValueError("Invalid DSH runtime profile field")
        settings[env_key] = str(value)
    use_key = data.get("use_instance_deepseek_key", False)
    scoped = data.get("scoped_evidence", False)
    if type(use_key) is not bool or type(scoped) is not bool:
        raise ValueError("Invalid DSH credential setting")
    settings["FFA_DSH_SCOPED_EVIDENCE"] = "1" if scoped else "0"
    if use_key:
        try:
            credential = _read_regular(root / "deepseek-key.txt", 1024).strip()
        except (OSError, ValueError):
            raise ValueError("Instance DeepSeek credential unavailable") from None
        if not re.fullmatch(r"[A-Za-z0-9._-]{16,256}", credential):
            raise ValueError("Invalid instance DeepSeek credential")
        settings["FFA_DSH_MODEL_API_KEY"] = credential
    return settings
