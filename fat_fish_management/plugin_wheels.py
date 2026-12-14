"""Resolve missing pure Python dependencies from an instance's offline wheel cache."""
from email.parser import BytesParser
import hashlib
import importlib.metadata
import importlib.util
from pathlib import Path
import sys
from zipfile import ZipFile

DIRECTORY = "_ffa_wheels"


def resolve(requirements, wheelhouse=None, owned=()):
    from packaging.requirements import Requirement
    from packaging.tags import sys_tags
    from packaging.utils import canonicalize_name, parse_wheel_filename
    from packaging.version import Version

    selected = {}
    lock = {}
    pending = list(requirements)
    while pending:
        req = Requirement(pending.pop())
        if req.marker and not req.marker.evaluate():
            continue
        key = canonicalize_name(req.name)
        if req.url or req.extras:
            raise ValueError("依赖包含外部链接或扩展选项，请复核")
        if key in lock:
            version = lock[key]
        elif key == "astrbot":
            from fat_fish_management.plugin_compatibility import HOST
            version = HOST
        else:
            try:
                dist = importlib.metadata.distribution(key)
                if DIRECTORY in Path(dist.locate_file("")).parts:
                    raise importlib.metadata.PackageNotFoundError(key)
                version = dist.version
            except importlib.metadata.PackageNotFoundError:
                choices = []
                for path in wheelhouse.glob("*.whl") if wheelhouse else ():
                    name, ver, _, tags = parse_wheel_filename(path.name)
                    if (name == key and ver in req.specifier and not path.is_symlink()
                            and any(t.platform == "any" and t.abi == "none" and t in set(sys_tags()) for t in tags)):
                        choices.append((ver, path))
                if not choices:
                    raise ValueError(f"缺少 {key} 的兼容纯 Python wheel")
                ver, path = max(choices)
                version = str(ver)
                with ZipFile(path) as archive:
                    meta, = [n for n in archive.namelist() if n.endswith(".dist-info/METADATA")]
                    info = BytesParser().parsebytes(archive.read(meta))
                    if canonicalize_name(info["Name"]) != key or Version(info["Version"]) != ver:
                        raise ValueError("wheel 元数据不符")
                    from packaging.specifiers import SpecifierSet
                    if ".".join(map(str, sys.version_info[:3])) not in SpecifierSet(info.get("Requires-Python", "")):
                        raise ValueError("wheel 需要不同 Python 版本")
                    pending.extend(info.get_all("Requires-Dist", []))
                selected[key] = path
        if not req.specifier.contains(version, prereleases=True):
            raise ValueError(f"{key} 与现有版本 {version} 冲突")
        lock[key] = version
    return lock, selected


def stage(directory, selected, owned):
    from fat_fish_management.migration_package import portable_name
    hashes, modules = {}, set()
    size = 0
    for key, path in selected.items():
        data = path.read_bytes()
        hashes[key] = hashlib.sha256(data).hexdigest()
        from io import BytesIO
        with ZipFile(BytesIO(data)) as archive:
            for entry in archive.infolist():
                if entry.is_dir():
                    continue
                size += entry.file_size
                name = portable_name(entry.filename)
                root = name.split("/", 1)[0]
                if size > 64 * 1024 * 1024 or root.endswith(".data") or name.endswith(".pth"):
                    raise ValueError("wheel 需要额外安装步骤或超出大小限制")
                if not root.endswith(".dist-info"):
                    module = root.removesuffix(".py")
                    if (not module.isidentifier() or module in modules or
                            (module not in owned and importlib.util.find_spec(module) is not None)):
                        raise ValueError(f"wheel 模块名 {module} 与宿主或其他包冲突")
                target = directory / DIRECTORY / name
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("xb") as stream:
                    stream.write(archive.read(entry))
            for name in archive.namelist():
                root = name.split("/", 1)[0]
                if not root.endswith(".dist-info"):
                    modules.add(root.removesuffix(".py"))
    return hashes, sorted(modules)


def activate(directory, record):
    if record.get("wheels"):
        path = str(directory / DIRECTORY)
        if path not in sys.path:
            sys.path.append(path)


def deactivate(directory):
    path = str(directory / DIRECTORY)
    if path in sys.path:
        sys.path.remove(path)
        for key, module in list(sys.modules.items()):
            source = getattr(module, "__file__", None)
            if isinstance(source, str) and Path(source).is_relative_to(path):
                sys.modules.pop(key, None)
        sys.path_importer_cache.pop(path, None)
