"""Resolve missing pure Python dependencies without changing the host."""
from email.parser import BytesParser
import hashlib
import importlib.metadata
import importlib.util
from pathlib import Path
import sys
from zipfile import ZipFile

DIRECTORY = "_ffa_wheels"


def resolve(requirements, wheelhouse=None, owned=(), *, download=False):
    import os
    from packaging.requirements import Requirement
    from packaging.specifiers import SpecifierSet
    from packaging.tags import sys_tags
    from packaging.utils import canonicalize_name, parse_wheel_filename
    from packaging.version import Version
    from fat_fish_management.plugin_download import Downloader, native_plan

    def parse(line):
        req = Requirement(line)
        if req.url:
            raise ValueError("依赖包含外部链接，请复核")
        return req

    def enabled(req, extras=()):
        return not req.marker or any(req.marker.evaluate({"extra": e}) for e in ("", *extras))

    pending = [r for r in map(parse, requirements) if enabled(r)]
    if not pending:
        return {}, {}
    offline = os.getenv("PIP_NO_INDEX", "").lower() not in ("", "false", "0", "no")
    downloader = Downloader(wheelhouse) if download and wheelhouse and not offline else None
    plan = native_plan([str(r) for r in pending]) if download else None
    if plan is not None:
        # Keep satisfied packages in the receipt. Always verify them, including
        # packages provided by other active plugins and the bundled host.
        missing = {canonicalize_name(n) for n in plan.missing_names}
        pending.sort(key=lambda r: canonicalize_name(r.name) in missing)
        if not missing and not any(r.extras for r in pending):
            downloader = None
    tags = {t for t in sys_tags() if t.platform == "any" and t.abi == "none"}
    python = ".".join(map(str, sys.version_info[:3]))
    selected, lock, expanded, metadata, errors = {}, {}, {}, {}, {}

    def choose(key, req):
        choices = []
        for path in wheelhouse.glob("*.whl") if wheelhouse else ():
            if path.is_symlink() or not path.is_file():
                continue
            try:
                name, ver, _, supported = parse_wheel_filename(path.name)
            except ValueError:
                continue
            if name == key and ver in req.specifier and supported.intersection(tags):
                choices.append((ver, path))
        if choices:
            return max(choices)
        if downloader:
            return downloader.fetch(key, req, tags)
        raise ValueError(f"缺少 {key} 的兼容纯 Python wheel")

    def locate(key, req):
        if key == "astrbot":
            from fat_fish_management.plugin_compatibility import HOST
            return HOST
        try:
            dist = importlib.metadata.distribution(key)
            if DIRECTORY in Path(dist.locate_file("")).parts:
                raise importlib.metadata.PackageNotFoundError(key)
        except importlib.metadata.PackageNotFoundError:
            if key.replace("-", "_") in sys.stdlib_module_names:
                raise ValueError(f"{key} 是标准库模块，请复核依赖声明")
        else:
            metadata[key] = dist
            return dist.version
        ver, path = choose(key, req)
        with ZipFile(path) as archive:
            meta, = [n for n in archive.namelist() if n.endswith(".dist-info/METADATA")]
            if archive.getinfo(meta).file_size > 2_000_000:
                raise ValueError("wheel 元数据超出限制")
            info = BytesParser().parsebytes(archive.read(meta))
            if canonicalize_name(info["Name"]) != key or Version(info["Version"]) != ver:
                raise ValueError("wheel 元数据不符")
            if python not in SpecifierSet(info.get("Requires-Python", "")):
                raise ValueError("wheel 需要不同 Python 版本")
        metadata[key] = info
        selected[key] = path
        return str(ver)

    while pending:
        req = pending.pop()
        key = canonicalize_name(req.name)
        if key in errors:
            continue
        if key not in lock:
            try:
                lock[key] = locate(key, req)
            except ValueError as exc:
                errors[key] = f"{key} ({exc})"
                continue
        if not req.specifier.contains(lock[key], prereleases=True):
            errors[key] = f"{key} 与现有版本 {lock[key]} 冲突"
            continue
        extras = {canonicalize_name(e) for e in req.extras}
        if key in expanded and extras <= expanded[key]:
            continue
        expanded.setdefault(key, set()).update(extras)
        if key not in selected and not extras:
            continue
        info = metadata[key] if key in selected else getattr(metadata.get(key), "metadata", None)
        if info is None or not extras <= {canonicalize_name(e) for e in info.get_all("Provides-Extra", [])}:
            raise ValueError(f"{key} 未声明所需扩展")
        for line in info.get_all("Requires-Dist", []):
            child = Requirement(line)
            if enabled(child, extras) and (key in selected or not enabled(child)):
                pending.append(parse(line))
    if errors:
        raise ValueError("、".join(errors.values()))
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
