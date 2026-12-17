"""Resolve compatible wheels into a plugin's private tree without changing the host."""
import base64
import csv
from email.parser import BytesParser
import hashlib
import importlib.metadata
import importlib.util
from io import BytesIO, TextIOWrapper
from pathlib import Path
import sys
import stat
from zipfile import ZipFile

DIRECTORY = "_ffa_wheels"
NATIVE_SUFFIXES = {".pyd", ".dll", ".exe"} if sys.platform == "win32" else {".so", ".dylib"}


def _check_helper(payload, platform):
    # Only package-local PE helpers. Never install a launcher into PATH.
    machine = {"win_amd64": 0x8664, "win_arm64": 0xAA64, "win32": 0x14C}.get(platform)
    offset = int.from_bytes(payload[60:64], "little")
    if (not machine or not payload.startswith(b"MZ") or offset < 64
            or payload[offset:offset + 4] != b"PE\0\0"
            or int.from_bytes(payload[offset + 4:offset + 6], "little") != machine):
        raise ValueError("wheel 辅助程序与本机平台不匹配")


def _stdlib(req):
    # Bare imports such as "re" are sometimes copied into requirements.txt.
    # Never silently satisfy a versioned distribution or extras with stdlib.
    if req.name not in sys.stdlib_module_names or req.specifier or req.extras:
        return False
    return importlib.util.find_spec(req.name) is not None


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

    pending = [r for r in map(parse, requirements) if enabled(r) and not _stdlib(r)]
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
    tags = set(sys_tags())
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
        raise ValueError(f"缺少 {key} 的本机兼容 wheel")

    def locate(key, req):
        if key == "astrbot":
            from fat_fish_management.plugin_compatibility import HOST
            return HOST
        if key.replace("-", "_") in sys.stdlib_module_names:
            raise ValueError(f"{key} 是标准库模块，请复核依赖声明")
        try:
            dist = importlib.metadata.distribution(key)
            if DIRECTORY in Path(dist.locate_file("")).parts:
                raise importlib.metadata.PackageNotFoundError(key)
        except importlib.metadata.PackageNotFoundError:
            pass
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


def _wheel_record(archive, path, key):
    """Validate the platform and bind native payloads to the wheel manifest."""
    from packaging.tags import parse_tag, sys_tags
    from packaging.utils import parse_wheel_filename

    name, _, _, tags = parse_wheel_filename(path.name)
    supported = tags.intersection(sys_tags())
    if name != key or not supported:
        raise ValueError("wheel 包名或平台不匹配")
    native = any(t.platform != "any" for t in supported)
    headers = [i for i in archive.infolist() if i.filename.endswith(".dist-info/WHEEL")]
    if not native and not headers:
        # Legacy pure packages without a manifest retain the stricter code scan.
        return False, None
    if len(headers) != 1 or headers[0].file_size > 65536:
        raise ValueError("缺少有效的本机 wheel 标记")
    info = BytesParser().parsebytes(archive.read(headers[0]))
    declared = {t for value in info.get_all("Tag", []) for t in parse_tag(value)}
    # A platform-specific bundle may ship a portable Python wrapper and
    # a standalone helper. Only the platform may narrow, never Python or ABI.
    if not declared.intersection(supported) and not (
        declared and all(t.platform == "any" and t.abi == "none" for t in declared)
        and any(t.abi == "none" and t.platform != "any" and
                any(d.interpreter == t.interpreter for d in declared) for t in supported)
        and not any(Path(n).suffix.lower() in {".pyd", ".so", ".dll", ".dylib"}
                    for n in archive.namelist())
    ):
        raise ValueError("wheel 内部平台标记不匹配")
    record = headers[0].filename.removesuffix("WHEEL") + "RECORD"
    if record not in archive.namelist() or archive.getinfo(record).file_size > 4 * 1024 * 1024:
        raise ValueError("本机 wheel 缺少有效的 RECORD")
    rows = {}
    with archive.open(record) as stream, TextIOWrapper(stream, encoding="utf8", newline="") as text:
        for filename, digest, size in csv.reader(text):
            if filename in rows:
                raise ValueError("wheel RECORD 文件重名")
            rows[filename] = (digest, size)
    return native, rows


def stage(directory, selected, owned, *, verified_files=None):
    from importlib.machinery import EXTENSION_SUFFIXES
    from fat_fish_management.migration_package import portable_name
    from fat_fish_management.plugin_inventory import PROTECTED
    hashes, modules = {}, set()
    size = compressed = 0
    seen = set()
    for key, path in selected.items():
        compressed += path.stat().st_size
        if compressed > 128 * 1024 * 1024:
            raise ValueError("wheel 超出缓存大小限制")
        data = path.read_bytes()
        hashes[key] = hashlib.sha256(data).hexdigest()
        with ZipFile(BytesIO(data)) as archive:
            native, record = _wheel_record(archive, path, key)
            current = set()
            for entry in archive.infolist():
                if stat.S_ISLNK(entry.external_attr >> 16):
                    raise ValueError("wheel 不能包含链接")
                if entry.is_dir():
                    continue
                size += entry.file_size
                name = portable_name(entry.filename)
                root = name.split("/", 1)[0]
                suffix = Path(name).suffix.lower()
                if name.casefold() in seen or len(seen) >= 20000:
                    raise ValueError("wheel 文件重名或数量过多")
                seen.add(name.casefold())
                # Keep man pages and Python CLI sources as inactive package files.
                # Do not relocate scripts or write to the interpreter's bin/share.
                ancillary = (record is not None and root.endswith(".data") and (
                    name.startswith(root + "/data/share/man/")
                    or name.startswith(root + "/scripts/") and suffix == ".py"))
                if (size > 256 * 1024 * 1024 or root.endswith(".data") and not ancillary
                        or suffix in {".pth", ".pyc", ".bat", ".cmd"}):
                    raise ValueError("wheel 需要额外安装步骤或超出大小限制")
                if suffix == ".exe" and (not native or sys.platform != "win32"
                                         or "/" not in name or not root.isidentifier()):
                    raise ValueError("wheel 辅助程序须位于本机包内")
                if suffix in {".pyd", ".dll", ".so", ".dylib"} and (not native or suffix not in NATIVE_SUFFIXES):
                    raise ValueError("原生扩展需要与本机平台匹配的 wheel")
                # Some meson wheels contain an empty marker named after the archive.
                if native and name == path.name and not entry.file_size:
                    continue
                library = native and root.endswith(".libs") and "/" in name
                # Top-level packaging notes and desktop folder metadata have no
                # import name. Keep normal size, collision, RECORD and file checks.
                metadata = "/" not in name and (
                    name.casefold() in {".ds_store", "thumbs.db", "license", "notice", "readme"}
                    or suffix in {".txt", ".rst", ".md"})
                if not root.endswith(".dist-info") and not library and not ancillary and not metadata:
                    module = root.removesuffix(".py")
                    if "/" not in name and suffix in NATIVE_SUFFIXES:
                        module = next((root.removesuffix(ext) for ext in EXTENSION_SUFFIXES if root.endswith(ext)), "")
                    if (not module.isidentifier() or module in modules or module.casefold() in PROTECTED
                            or module.casefold() in {"fat_fish", "fat_fish_management"}
                            or module.casefold() in sys.stdlib_module_names
                            or module not in current and module not in owned and importlib.util.find_spec(module) is not None):
                        raise ValueError(f"wheel 模块名 {module} 与宿主或其他包冲突")
                    current.add(module)
                payload = archive.read(entry)
                if record is not None and not name.endswith(".dist-info/RECORD"):
                    digest = base64.urlsafe_b64encode(hashlib.sha256(payload).digest()).rstrip(b"=").decode()
                    if record.get(name) != ("sha256=" + digest, str(len(payload))):
                        raise ValueError("本机 wheel 文件与 RECORD 摘要不符")
                    if verified_files is not None:
                        verified_files.add(DIRECTORY + "/" + name)
                if suffix == ".exe":
                    from packaging.tags import platform_tags
                    _check_helper(payload, next(platform_tags()))
                target = directory / DIRECTORY / name
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("xb") as stream:
                    stream.write(payload)
            modules.update(current)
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
