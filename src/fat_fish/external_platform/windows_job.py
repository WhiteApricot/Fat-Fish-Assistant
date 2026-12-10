"""Windows job containment before a runtime can create descendants."""

import ctypes as c
from ctypes import wintypes as w
import re
import time
from uuid import uuid4

from fat_fish.external_platform.process_fence import record_guard


class _BasicLimits(c.Structure):
    _fields_ = [
        ("process_time", c.c_int64), ("job_time", c.c_int64), ("flags", w.DWORD),
        ("min_working_set", c.c_size_t), ("max_working_set", c.c_size_t),
        ("active_process_limit", w.DWORD), ("affinity", c.c_size_t),
        ("priority", w.DWORD), ("scheduling_class", w.DWORD),
    ]


class _IoCounters(c.Structure):
    _fields_ = [(name, c.c_uint64) for name in (
        "reads", "writes", "other", "read_bytes", "write_bytes", "other_bytes")]


class _Accounting(c.Structure):
    _fields_ = [(name, c.c_int64) for name in ("user", "kernel", "period_user", "period_kernel")] + [
        (name, w.DWORD) for name in ("faults", "total", "active", "terminated")]


class _ExtendedLimits(c.Structure):
    _fields_ = [("basic", _BasicLimits), ("io", _IoCounters)] + [
        (name, c.c_size_t) for name in ("process_limit", "job_limit", "peak_process", "peak_job")]


# The shim reads exactly one byte before launching the runtime and leaves subsequent
# bytes for JSON-RPC. If assignment fails, the parent closes stdin instead.
WAIT_AND_LAUNCH = (
    "import os, subprocess, sys; "
    "sys.exit(subprocess.call(sys.argv[1:]) if os.read(0, 1) == b'R' else 1)"
)
WAIT_AND_LAUNCH_WITH_FILE = (
    "import os, subprocess, sys\n"
    "if os.read(0, 1) != b'R':\n"
    "    sys.exit(1)\n"
    "with open(sys.argv[1], 'rb') as source:\n"
    "    sys.exit(subprocess.call(sys.argv[2:], stdin=source))\n"
)


class WindowsJob:
    @staticmethod
    def _kernel():
        api = c.WinDLL("kernel32", use_last_error=True)
        api.CreateJobObjectW.argtypes = (c.c_void_p, w.LPCWSTR)
        api.CreateJobObjectW.restype = w.HANDLE
        api.OpenJobObjectW.argtypes = (w.DWORD, w.BOOL, w.LPCWSTR)
        api.OpenJobObjectW.restype = w.HANDLE
        api.SetInformationJobObject.argtypes = (w.HANDLE, c.c_int, c.c_void_p, w.DWORD)
        api.OpenProcess.argtypes = (w.DWORD, w.BOOL, w.DWORD)
        api.OpenProcess.restype = w.HANDLE
        api.AssignProcessToJobObject.argtypes = (w.HANDLE, w.HANDLE)
        api.CloseHandle.argtypes = (w.HANDLE,)
        api.TerminateJobObject.argtypes = (w.HANDLE, w.UINT)
        api.QueryInformationJobObject.argtypes = (w.HANDLE, c.c_int, c.c_void_p, w.DWORD, c.c_void_p)
        return api

    def __init__(self, pid, *, memory_bytes=None, max_processes=None):
        self._api = api = self._kernel()
        name = "Global\\FFA-external-" + uuid4().hex
        tracked = record_guard("windows_job", name)
        c.set_last_error(0)
        self._handle = api.CreateJobObjectW(None, name if tracked else None)
        error = c.get_last_error()
        if not self._handle:
            raise c.WinError(error)
        if tracked and error == 183:
            self.close()
            raise OSError("External Windows job name was already allocated")
        try:
            limits = _ExtendedLimits()
            limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if memory_bytes is not None:
                limits.basic.flags |= 0x0200  # JOB_OBJECT_LIMIT_JOB_MEMORY
                limits.job_limit = memory_bytes
            if max_processes is not None:
                limits.basic.flags |= 0x0008  # JOB_OBJECT_LIMIT_ACTIVE_PROCESS
                limits.basic.active_process_limit = max_processes
            if not api.SetInformationJobObject(self._handle, 9, c.byref(limits), c.sizeof(limits)):
                raise c.WinError(c.get_last_error())
            process = api.OpenProcess(0x0101, False, pid)  # PROCESS_SET_QUOTA | PROCESS_TERMINATE
            if not process:
                raise c.WinError(c.get_last_error())
            try:
                if not api.AssignProcessToJobObject(self._handle, process):
                    raise c.WinError(c.get_last_error())
            finally:
                api.CloseHandle(process)
        except BaseException:
            self.close()
            raise

    @classmethod
    def clean_previous(cls, name):
        prefix = "Global\\FFA-external-"
        if not name.startswith(prefix) or not re.fullmatch(r"[0-9a-f]{32}", name[len(prefix):]):
            raise ValueError("Unexpected Windows job name")
        api = cls._kernel()
        handle = api.OpenJobObjectW(0x0004 | 0x0008, False, name)  # QUERY | TERMINATE
        if not handle:
            error = c.get_last_error()
            if error == 2:  # Job objects are destroyed only after associated processes terminate.
                return
            raise c.WinError(error)
        job = cls.__new__(cls)
        job._api, job._handle = api, handle
        try:
            job.terminate_and_wait()
        finally:
            job.close()

    def terminate_and_wait(self):
        if not self._api.TerminateJobObject(self._handle, 1):
            raise c.WinError(c.get_last_error())
        deadline = time.monotonic() + 5
        accounting = _Accounting()
        while True:
            if not self._api.QueryInformationJobObject(
                    self._handle, 1, c.byref(accounting), c.sizeof(accounting), None):
                raise c.WinError(c.get_last_error())
            if not accounting.active:
                self.close()
                return
            if time.monotonic() >= deadline:
                raise TimeoutError("DSH Windows job did not become empty")
            time.sleep(.02)

    def close(self):
        if self._handle:
            if not self._api.CloseHandle(self._handle):
                raise c.WinError(c.get_last_error())
            self._handle = None
