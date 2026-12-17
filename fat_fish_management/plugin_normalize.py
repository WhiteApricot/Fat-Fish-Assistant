"""Normalize packaging conventions on a disposable copy before native inspection."""
import codecs
from contextlib import contextmanager
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory

from fat_fish_management.plugin_inventory import fingerprint, identifier


def _skip_bytecode(parent, names):
    parent = Path(parent)
    if parent.name != "__pycache__":
        return []
    return [name for name in names if name.lower().endswith(".pyc") and (parent / name).is_file()]


def _normalize_metadata(path):
    import yaml

    data = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    name = data.get("name") if isinstance(data, dict) else None
    if not isinstance(name, str) or not re.fullmatch(r"\w+(?:[ -]+\w+)+", name):
        return
    # Keep the display label while using a stable module name across uploads and updates.
    data["name"] = identifier(re.sub("[ -]+", "_", name))
    data.setdefault("display_name", name)
    path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")


@contextmanager
def normalized_package(package, parent=None):
    from fat_fish_management.plugin_wheels import DIRECTORY
    package = Path(package)
    if (package / DIRECTORY).exists():
        raise ValueError("插件包含保留的依赖目录")
    # Reject links and native binaries before copying. Only discard cached bytecode.
    original = fingerprint(package)
    with TemporaryDirectory(dir=parent) as temp:
        directory = Path(temp) / "plugin"
        if Path(temp).resolve().is_relative_to(package.resolve()):
            raise ValueError("插件目录不能包含暂存目录")
        shutil.copytree(package, directory, symlinks=True, ignore=_skip_bytecode)
        if fingerprint(directory, staged=True) != original:
            raise ValueError("暂存期间插件文件发生变化")
        metadata = [directory / key for key in ("metadata.yaml", "metadata.yml") if key in original]
        if len(metadata) == 1:
            _normalize_metadata(metadata[0])
        if "requirements.txt" in original:
            path = directory / "requirements.txt"
            raw = path.read_bytes()
            if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
                path.write_bytes(raw.decode("utf-16").encode("utf-8"))
        yield directory
