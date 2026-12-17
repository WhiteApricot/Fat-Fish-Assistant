"""Accepted native plugins belong to an instance, never to the release."""
import hashlib
import json
import keyword
import os
from pathlib import Path

PROTECTED = {"fat_fish_core", "fat_fish_guard", "fat_fish_forwards", "fat_fish_health",
             "fat_fish_reminders", "astrbot_plugin_continuous_message", "meme_manager",
             "astrbot_plugin_livingmemory", "astrbot", "__init__", "__pycache__"}


def identifier(name):
    if (not isinstance(name, str) or not name.isidentifier() or keyword.iskeyword(name)
            or name.casefold() in PROTECTED or Path(name).is_reserved()):
        raise ValueError("插件标识无效或属于受保护组件")
    return name


def inventory(instance):
    path = instance / "private/plugin-inventory.json"
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema") != 1 or not isinstance(data.get("plugins"), dict):
        raise ValueError("插件收据格式不支持")
    records = data["plugins"]
    if len({identifier(name).casefold() for name in records}) != len(records):
        raise ValueError("插件标识重名")
    return records


def atomic_json(path, data):
    temp = path.with_suffix(".pending")
    with temp.open("w", encoding="utf-8") as stream:
        json.dump(data, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    temp.replace(path)


def save(instance, records):
    atomic_json(instance / "private/plugin-inventory.json", {"schema": 1, "plugins": records})


def fingerprint(directory, *, staged=False, managed_wheels=False):
    from fat_fish_management.plugin_wheels import DIRECTORY, NATIVE_SUFFIXES
    files = {}
    seen = set()
    if not directory.is_dir() or directory.is_symlink() or directory.is_junction():
        raise ValueError("插件目录无效")
    for path in directory.rglob("*"):
        if path.is_symlink() or path.is_junction():
            raise ValueError("插件不能包含链接")
        relative = path.relative_to(directory)
        key = relative.as_posix()
        if key.casefold() in seen:
            raise ValueError("插件文件重名")
        seen.add(key.casefold())
        if path.is_dir():
            continue
        if path.suffix.lower() == ".pyc" and "__pycache__" in relative.parts and not staged:
            continue
        suffix = path.suffix.lower()
        native = (relative.parts[0] == DIRECTORY and suffix in NATIVE_SUFFIXES and (managed_wheels or not staged))
        if not path.is_file() or (not native and suffix in {".pyc", ".pyd", ".dll", ".so", ".dylib", ".exe", ".pth"}):
            raise ValueError("含预编译文件或特殊文件，需独立环境复核")
        with path.open("rb") as stream:
            files[key] = hashlib.file_digest(stream, "sha256").hexdigest()
    if "main.py" not in files:
        raise ValueError("插件缺少 main.py")
    return files


def checksum(files):
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def verified_files(instance, plugins, release):
    if (instance / "private/plugin-journal.json").exists():
        raise ValueError("插件操作中断，请停机运行 recover-plugin")
    locked = {path.name.casefold() for path in (release / "plugins").iterdir()} if (release / "plugins").exists() else set()
    expected = set()
    for name, record in inventory(instance).items():
        if name.casefold() in locked:
            raise ValueError("市场插件与发行组件重名")
        files = fingerprint(plugins / name)
        if files != record["files"] or checksum(files) != record["sha256"]:
            raise ValueError(f"插件 {name} 文件与安装收据不符")
        expected.update(f"{name}/{key}" for key in files)
    return expected
