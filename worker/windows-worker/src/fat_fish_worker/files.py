"""Worker filesystem operations under explicitly registered Windows roots."""

from contextlib import contextmanager, ExitStack
import ctypes
from ctypes import wintypes as w
from fnmatch import fnmatchcase
import hashlib
import os
from pathlib import Path
import re
import stat
from uuid import uuid4

from .artifacts import filename, BLOCK, MAX_FILE
from .policy import WorkError, rooted, reparse


@contextmanager
def locked_parent(root, item):
    if os.name != "nt":
        yield
        return
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.restype = w.HANDLE
    k.CreateFileW.argtypes = (w.LPCWSTR, w.DWORD, w.DWORD, ctypes.c_void_p, w.DWORD, w.DWORD, w.HANDLE)
    k.CloseHandle.argtypes = (w.HANDLE,)
    k.GetFinalPathNameByHandleW.restype = w.DWORD
    k.GetFinalPathNameByHandleW.argtypes = (w.HANDLE, w.LPWSTR, w.DWORD, w.DWORD)
    with ExitStack() as stack:
        parents = [root]
        for part in item.parent.relative_to(root).parts:
            parents.append(parents[-1] / part)
        for path in parents:
            handle = k.CreateFileW(str(path), 0, 3, None, 3, 0x02000000 | 0x00200000, None)
            if handle in (None, ctypes.c_void_p(-1).value):
                raise WorkError("permission_denied")
            stack.callback(k.CloseHandle, handle)
            actual = ctypes.create_unicode_buffer(32768)
            size = k.GetFinalPathNameByHandleW(handle, actual, len(actual), 0)
            if not 0 < size < len(actual) or os.path.normcase(actual.value[4:]) != os.path.normcase(str(path)):
                raise WorkError("target_changed")
            if reparse(path):
                raise WorkError("permission_denied")
        yield


def _combined(config, alias, relative, *, missing=False):
    _, item = rooted(config, alias, relative, missing=missing)
    # Preserve the configured absolute path spelling but reject redirected ancestors.
    root = Path(config["roots"][alias])
    resolved = root.resolve(strict=True)
    if os.path.normcase(str(root)) != os.path.normcase(str(resolved)):
        raise WorkError("permission_denied", "redirected root")
    return resolved, item


def _safe_read(path):
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        return os.fdopen(fd, "rb")
    import msvcrt
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.restype = w.HANDLE
    k.CreateFileW.argtypes = (w.LPCWSTR, w.DWORD, w.DWORD, ctypes.c_void_p, w.DWORD, w.DWORD, w.HANDLE)
    k.CloseHandle.argtypes = (w.HANDLE,)
    handle = k.CreateFileW(str(path), 0x80000000, 1, None, 3, 0x00200000, None)
    if handle in (None, ctypes.c_void_p(-1).value):
        raise WorkError("target_busy")
    try:
        if reparse(path):
            raise WorkError("permission_denied")
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        k.CloseHandle(handle)
        raise
    return os.fdopen(fd, "rb")


def find(config, params, *, recursive):
    root, start = _combined(config, params.get("root"), params.get("path", ""))
    if not start.is_dir():
        raise WorkError("invalid_argument")
    query = params.get("query", "*")
    if not isinstance(query, str) or len(query) > 128:
        raise WorkError("invalid_argument")
    if not any(c in query for c in "*?["):
        query = f"*{query}*"
    results = []
    scanned = 0
    work = [(start, 0)]
    while work and scanned < 2048 and len(results) < 100:
        folder, depth = work.pop()
        with locked_parent(root, folder / "_"):
            for item in folder.iterdir():
                scanned += 1
                if scanned > 2048 or len(results) >= 100:
                    break
                if reparse(item):
                    continue
                info = item.stat()
                is_dir = stat.S_ISDIR(info.st_mode)
                if recursive and is_dir and depth < 4:
                    work.append((item, depth + 1))
                if fnmatchcase(item.name.casefold(), query.casefold()):
                    results.append(dict(path=item.relative_to(root).as_posix(), directory=is_dir, size=info.st_size))
    return dict(items=results, truncated=bool(work or scanned >= 2048 or len(results) >= 100))


def get(config, params, artifacts):
    root, item = _combined(config, params.get("root"), params.get("path", ""))
    with locked_parent(root, item):
        with _safe_read(item) as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise WorkError("permission_denied")
            return artifacts.publish_stream(stream, item.name, info.st_size)


def _target(item, stream, authorized):
    info = os.fstat(stream.fileno())
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_ino
            or getattr(info, "st_file_attributes", 0) & 0x400):
        raise WorkError("permission_denied")
    if info.st_size > MAX_FILE:
        raise WorkError("artifact_too_large")
    identity = hashlib.sha256(os.fsencode(os.path.normcase(str(item))))
    for value in (info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns, info.st_size):
        identity.update(f"/{value}".encode("ascii"))
    digest = hashlib.sha256()
    while block := stream.read(BLOCK):
        if not authorized():
            raise WorkError("permission_denied")
        digest.update(block)
    if not authorized():
        raise WorkError("permission_denied")
    return dict(filename=item.name, size=info.st_size, sha256=digest.hexdigest(),
                target_identity=identity.hexdigest())


def inspect(config, params, authorized):
    if set(params) != {"root", "path"}:
        raise WorkError("invalid_argument")
    root, item = _combined(config, params["root"], params["path"])
    with locked_parent(root, item), _safe_read(item) as stream:
        return _target(item, stream, authorized)


def _copy(src, dest, authorized):
    size = 0
    while block := src.read(BLOCK):
        if not authorized():
            raise WorkError("permission_denied")
        dest.write(block)
        size += len(block)
    dest.flush()
    os.fsync(dest.fileno())
    return size


def _overwrite(item, params, data_path, authorized):
    digest, identity = params.get("expected_sha256"), params.get("target_identity")
    if any(not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
           for value in (digest, identity)):
        raise WorkError("invalid_argument")
    from .win_transaction import overwrite_transaction

    with overwrite_transaction(item) as (dest, commit):
        current = _target(item, dest, authorized)
        if current["sha256"] != digest or current["target_identity"] != identity:
            raise WorkError("target_changed")
        with _safe_read(data_path) as src:
            dest.seek(0)
            size = _copy(src, dest, authorized)
            dest.truncate(size)
            dest.flush()
            os.fsync(dest.fileno())
        commit(authorized)
    return dict(path=item.name, size=size, overwritten=True)


def put(config, params, data_path, authorized):
    name = filename(params.get("filename"))
    root, item = _combined(config, params.get("root"), name, missing=True)
    overwrite = params.get("overwrite", False)
    if type(overwrite) is not bool or (not overwrite and {"expected_sha256", "target_identity"} & params.keys()):
        raise WorkError("invalid_argument")
    if not authorized():
        raise WorkError("permission_denied")
    temporary = root / (".ffa-" + uuid4().hex + ".tmp")
    with locked_parent(root, item):
        if overwrite:
            return _overwrite(item, params, data_path, authorized)
        try:
            with _safe_read(data_path) as src, temporary.open("xb") as dest:
                size = _copy(src, dest, authorized)
            if not authorized():
                raise WorkError("permission_denied")
            for attempt in range(100):
                destination = item if not attempt else item.with_name(f"{item.stem} ({attempt}){item.suffix}")
                try:
                    if os.name == "nt":
                        # Windows rename is create-only when the destination already exists.
                        temporary.rename(destination)
                    else:
                        os.link(temporary, destination)
                    break
                except FileExistsError:
                    if not authorized():
                        raise WorkError("permission_denied") from None
            else:
                raise WorkError("name_conflict")
        finally:
            temporary.unlink(missing_ok=True)
    return dict(path=destination.name, size=size)
