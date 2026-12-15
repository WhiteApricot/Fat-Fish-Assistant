"""Execute only registered commands and clean up their process trees."""

import asyncio
from contextlib import asynccontextmanager
import ctypes
from ctypes import wintypes as w
import inspect
import os
from pathlib import Path
import signal
import subprocess

from . import files
from contextlib import ExitStack
import hashlib
from .policy import WorkError


class _Job:
    def __init__(self):
        k = self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        self.bind("CreateJobObjectW", w.HANDLE, ctypes.c_void_p, w.LPCWSTR)
        self.bind("SetInformationJobObject", w.BOOL, w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD)
        self.bind("QueryInformationJobObject", w.BOOL, w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD,
                  ctypes.c_void_p)
        self.bind("TerminateJobObject", w.BOOL, w.HANDLE, w.UINT)
        self.bind("OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
        self.bind("AssignProcessToJobObject", w.BOOL, w.HANDLE, w.HANDLE)
        self.bind("CreateToolhelp32Snapshot", w.HANDLE, w.DWORD, w.DWORD)
        self.bind("Thread32First", w.BOOL, w.HANDLE, ctypes.c_void_p)
        self.bind("Thread32Next", w.BOOL, w.HANDLE, ctypes.c_void_p)
        self.bind("OpenThread", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
        self.bind("ResumeThread", w.DWORD, w.HANDLE)
        self.bind("CloseHandle", w.BOOL, w.HANDLE)
        self.handle = k.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        # JOBOBJECT_EXTENDED_LIMIT_INFORMATION, x64 structure, LimitFlags is at offset 16.
        info = ctypes.create_string_buffer(144)
        w.DWORD.from_buffer(info, 16).value = 0x2000
        if not k.SetInformationJobObject(self.handle, 9, info, len(info)):
            self.close()
            raise ctypes.WinError(ctypes.get_last_error())

    def bind(self, name, restype, *argtypes):
        func = getattr(self.api, name)
        func.restype, func.argtypes = restype, argtypes

    def attach_and_resume(self, pid):
        k = self.api
        process = k.OpenProcess(0x0100 | 0x0001, False, pid)
        if not process:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not k.AssignProcessToJobObject(self.handle, process):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            k.CloseHandle(process)

        class ThreadEntry(ctypes.Structure):
            _fields_ = [("size", w.DWORD), ("usage", w.DWORD), ("id", w.DWORD),
                        ("pid", w.DWORD), ("priority", w.LONG), ("delta", w.LONG),
                        ("flags", w.DWORD)]

        snapshot = k.CreateToolhelp32Snapshot(4, 0)
        if snapshot in (None, ctypes.c_void_p(-1).value):
            raise ctypes.WinError(ctypes.get_last_error())
        entry = ThreadEntry()
        entry.size = ctypes.sizeof(entry)
        try:
            again = k.Thread32First(snapshot, ctypes.byref(entry))
            while again:
                if entry.pid == pid:
                    thread = k.OpenThread(2, False, entry.id)
                    if not thread:
                        raise ctypes.WinError(ctypes.get_last_error())
                    try:
                        if k.ResumeThread(thread) == 0xFFFFFFFF:
                            raise ctypes.WinError(ctypes.get_last_error())
                        return
                    finally:
                        k.CloseHandle(thread)
                entry.size = ctypes.sizeof(entry)
                again = k.Thread32Next(snapshot, ctypes.byref(entry))
        finally:
            k.CloseHandle(snapshot)
        raise OSError("suspended process did not expose an initial thread")

    def close(self):
        if self.handle:
            self.api.CloseHandle(self.handle)
            self.handle = None

    async def stop(self):
        if not self.api.TerminateJobObject(self.handle, 1):
            raise WorkError("outcome_unknown", "could not close owned Windows process tree")
        counts = ctypes.create_string_buffer(48)
        for _ in range(40):
            if not self.api.QueryInformationJobObject(self.handle, 1, counts, len(counts), None):
                break
            if w.DWORD.from_buffer(counts, 40).value == 0:
                return
            await asyncio.sleep(.05)
        raise WorkError("outcome_unknown", "Windows process tree exit was not confirmed")


@asynccontextmanager
async def process_stream(argv, *, cwd, env=None, limit=1024 * 1024):
    if not argv or not Path(argv[0]).is_absolute():
        raise WorkError("invalid_argument", "an absolute registered executable is required")
    windows = os.name == "nt"
    job = _Job() if windows else None
    process = None
    attached = False
    options = dict(creationflags=subprocess.CREATE_NO_WINDOW | 0x4) if windows else dict(start_new_session=True)
    try:
        start = asyncio.create_task(asyncio.create_subprocess_exec(
            *argv, cwd=cwd, env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, limit=limit, **options
        ))
        try:
            process = await asyncio.shield(start)
        except asyncio.CancelledError:
            process = await start
            raise
        if job:
            job.attach_and_resume(process.pid)
            attached = True
        yield process
    finally:
        try:
            if job and attached:
                await job.stop()
        finally:
            if job:
                job.close()
            if process is not None:
                if not windows:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                if process.returncode is None:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                    await process.wait()


async def run_process(argv, *, cwd, env=None, output_bytes=8388608, process_input=None, on_stdout=None):
    async def read(stream, callback=None):
        parts = bytearray()
        while data := await (stream.readline() if callback else stream.read(65536)):
            if callback:
                reply = callback(data)
                if inspect.isawaitable(reply):
                    await reply
            room = max(0, output_bytes - len(parts))
            parts.extend(data[:room])
        return bytes(parts)

    async with process_stream(argv, cwd=cwd, env=env) as process:
        if process_input is not None:
            process.stdin.write(process_input)
            await process.stdin.drain()
        process.stdin.close()
        async with asyncio.TaskGroup() as tg:
            stdout = tg.create_task(read(process.stdout, on_stdout))
            stderr = tg.create_task(read(process.stderr))
            exit_code = tg.create_task(process.wait())
        return {"returncode": exit_code.result(), "stdout": stdout.result(), "stderr": stderr.result()}


def pin_file(stack, path):
    if not path.is_absolute() or ".." in path.parts:
        raise WorkError("invalid_configuration")
    if os.name == "nt":
        if ctypes.windll.kernel32.GetDriveTypeW(str(path.anchor)) != 3 or ":" in str(path)[2:]:
            raise WorkError("permission_denied")
    stack.enter_context(files.locked_parent(Path(path.anchor), path))
    stream = stack.enter_context(files._safe_read(path))
    info = os.fstat(stream.fileno())
    if not os.path.samestat(info, path.stat()):
        raise WorkError("target_changed")
    return hashlib.file_digest(stream, "sha256").hexdigest(), (info.st_dev, info.st_ino)


def approved_spec(spec):
    with ExitStack() as stack:
        digest, identity = pin_file(stack, Path(spec["path"]))
        runner, runner_identity = pin_file(stack, Path(spec["executable"]))
        if spec.get("executable_sha256", runner) != runner:
            raise WorkError("target_changed")
        return dict(spec, sha256=digest, executable_sha256=runner,
                    identity=list(identity), executable_identity=list(runner_identity))


async def run_script(config, params, output_bytes):
    script_id = params.get("script_id")
    if not isinstance(script_id, str) or script_id not in config.get("scripts", {}):
        raise WorkError("permission_denied", "script has not been registered")
    spec = config["scripts"][script_id]
    target, executable, cwd = (Path(spec[key]) for key in ("path", "executable", "cwd"))
    if not all(item.is_absolute() for item in (target, executable, cwd)):
        raise WorkError("invalid_configuration")
    supplied = params.get("args", {})
    accepted = spec.get("parameters", {})
    if not isinstance(supplied, dict) or set(supplied) - set(accepted):
        raise WorkError("invalid_argument")
    argv = [str(executable), *spec.get("prefix", []), str(target)]
    for key, value in supplied.items():
        choices = accepted[key]
        if not isinstance(value, str) or value not in choices:
            raise WorkError("invalid_argument")
        argv.extend(["-" + key if spec.get("kind") == "powershell" else "--" + key, value])
    environment = {k: v for k, v in os.environ.items() if k.upper() in {
        "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "PATH"
    }}
    with ExitStack() as stack:
        if os.name != "nt":
            raise WorkError("capability_unavailable")
        stack.enter_context(files.locked_parent(Path(cwd.anchor), cwd / "entry"))
        for path, prefix in ((target, ""), (executable, "executable_")):
            digest, identity = pin_file(stack, path)
            expected = spec.get(prefix + "sha256", digest if prefix else None)
            if (digest != expected
                    or list(identity) != spec.get(prefix + "identity", list(identity))):
                raise WorkError("target_changed")
        result = await run_process(argv, cwd=cwd, env=environment, output_bytes=output_bytes)
    return dict(returncode=result["returncode"], stdout=result["stdout"].decode("utf-8", "replace"),
                stderr=result["stderr"].decode("utf-8", "replace"))
