"""Launch an explicitly scoped Windows AppContainer without network capabilities."""

from contextlib import ExitStack, contextmanager
import ctypes as c
from ctypes import wintypes as w
import hashlib
import os
from pathlib import Path
import subprocess
from uuid import uuid4

from fat_fish.external_platform.process_priority import ProcessCleanupUnconfirmed
from fat_fish.external_platform.windows_job import WindowsJob


class _SecurityCapabilities(c.Structure):
    _fields_ = [("sid", c.c_void_p), ("capabilities", c.c_void_p),
                ("count", w.DWORD), ("reserved", w.DWORD)]


class _StartupInfo(c.Structure):
    _fields_ = [
        ("size", w.DWORD), ("reserved", w.LPWSTR), ("desktop", w.LPWSTR), ("title", w.LPWSTR),
        ("x", w.DWORD), ("y", w.DWORD), ("width", w.DWORD), ("height", w.DWORD),
        ("x_chars", w.DWORD), ("y_chars", w.DWORD), ("fill", w.DWORD), ("flags", w.DWORD),
        ("show", w.WORD), ("reserved_size", w.WORD), ("reserved_data", c.c_void_p),
        ("stdin", w.HANDLE), ("stdout", w.HANDLE), ("stderr", w.HANDLE),
    ]


class _StartupInfoEx(c.Structure):
    _fields_ = [("info", _StartupInfo), ("attributes", c.c_void_p)]


class _ProcessInfo(c.Structure):
    _fields_ = [("process", w.HANDLE), ("thread", w.HANDLE), ("pid", w.DWORD), ("tid", w.DWORD)]


class _Trustee(c.Structure):
    _fields_ = [("multiple", c.c_void_p), ("multiple_operation", c.c_int),
                ("form", c.c_int), ("type", c.c_int), ("name", c.c_void_p)]


class _ExplicitAccess(c.Structure):
    _fields_ = [("permissions", w.DWORD), ("mode", c.c_int), ("inheritance", w.DWORD),
                ("trustee", _Trustee)]


def _bind(dll, name, result, *parameters):
    fn = getattr(dll, name)
    fn.restype = result
    fn.argtypes = parameters
    return fn


def _ok(value):
    if not value:
        raise c.WinError(c.get_last_error())
    return value


def _status(code):
    if code:
        raise c.WinError(code)


def _hresult(code):
    if code:
        raise OSError(f"Windows AppContainer profile operation failed (0x{code & 0xffffffff:08x})")


def _local_path(path):
    path = Path(path).resolve(strict=True)
    if not path.is_absolute() or path.drive.startswith("\\"):
        raise ValueError("An absolute local AppContainer path is required")
    return path


class SandboxProcess:
    def __init__(self, kernel, process, job, pid, argv):
        self._kernel, self._process, self._job = kernel, process, job
        self.pid, self.args = pid, argv
        self.returncode = None

    def poll(self):
        if self._process and self._kernel.WaitForSingleObject(self._process, 0) == 0:
            exit_code = w.DWORD()
            _ok(self._kernel.GetExitCodeProcess(self._process, c.byref(exit_code)))
            self.returncode = exit_code.value
        return self.returncode

    def wait(self, timeout=None):
        if not self._process:
            return self.returncode
        milliseconds = 0xffffffff if timeout is None else min(0xfffffffe, max(0, int(timeout * 1000)))
        result = self._kernel.WaitForSingleObject(self._process, milliseconds)
        if result == 258:
            raise subprocess.TimeoutExpired(self.args, timeout)
        if result != 0:
            raise c.WinError(c.get_last_error())
        return self.poll()

    def terminate(self):
        if self._job is not None:
            job, self._job = self._job, None
            try:
                job.terminate_and_wait()
            except OSError as error:
                raise ProcessCleanupUnconfirmed("Windows AppContainer did not stop") from error
            finally:
                job.close()

    def close(self):
        try:
            self.terminate()
            self.poll()
        finally:
            if self._process:
                _ok(self._kernel.CloseHandle(self._process))
                self._process = None


class AppContainer:
    """A fresh AppContainer SID with zero capabilities and strictly scoped handle inheritance."""

    def __init__(self):
        self._resources = ExitStack()
        self._package_sid = c.c_void_p()

    def __enter__(self):
        # Profile names are intentionally never reused, including loopback exemptions.
        name = "FFA.Isolated." + uuid4().hex
        userenv = c.WinDLL("userenv", use_last_error=True)
        self._kernel = c.WinDLL("kernel32", use_last_error=True)
        self._advapi = c.WinDLL("advapi32", use_last_error=True)
        pointer = c.POINTER(c.c_void_p)
        create = _bind(userenv, "CreateAppContainerProfile", c.c_long,
                       w.LPCWSTR, w.LPCWSTR, w.LPCWSTR, c.c_void_p, w.DWORD, pointer)
        delete = _bind(userenv, "DeleteAppContainerProfile", c.c_long, w.LPCWSTR)
        free_sid = _bind(self._advapi, "FreeSid", c.c_void_p, c.c_void_p)
        local_free = _bind(self._kernel, "LocalFree", c.c_void_p, c.c_void_p)
        convert = _bind(self._advapi, "ConvertSidToStringSidW", w.BOOL, c.c_void_p, pointer)
        folder = _bind(userenv, "GetAppContainerFolderPath", c.c_long, w.LPCWSTR, pointer)
        free_ole = _bind(c.WinDLL("ole32"), "CoTaskMemFree", None, c.c_void_p)
        with ExitStack() as cleanup:
            _hresult(create(name, name, "Fat-Fish local execution", None, 0, c.byref(self._package_sid)))
            cleanup.callback(_hresult_after_call, delete, name)
            cleanup.callback(free_sid, self._package_sid)
            sid = c.c_void_p()
            _ok(convert(self._package_sid, c.byref(sid)))
            try:
                self.sid = c.wstring_at(sid)
            finally:
                local_free(sid)
            profile = c.c_void_p()
            _hresult(folder(self.sid, c.byref(profile)))
            try:
                self.profile = Path(c.wstring_at(profile))
            finally:
                free_ole(profile)
            self._resources = cleanup.pop_all()
        return self

    def __exit__(self, *exc):
        self._resources.__exit__(*exc)

    def grant(self, path, *, access="read", inherit=False):
        """Grant this SID access to an explicit local path for the context lifetime."""
        path = _local_path(path)
        rights = {"read": 0x120089, "execute": 0x1200a9, "modify": 0x1301bf}
        mask = rights[access]
        if path.is_dir():
            mask |= 0x20  # FILE_TRAVERSE
        self._change_acl(path, mask, mode=1, inheritance=3 if inherit else 0)
        self._resources.callback(self._change_acl, path, 0, mode=4)
        return path

    def _change_acl(self, path, mask, *, mode, inheritance=0):
        api = self._advapi
        pointer = c.POINTER(c.c_void_p)
        get = _bind(api, "GetNamedSecurityInfoW", w.DWORD, w.LPCWSTR, c.c_int, w.DWORD,
                    pointer, pointer, pointer, pointer, pointer)
        set_ = _bind(api, "SetNamedSecurityInfoW", w.DWORD, w.LPCWSTR, c.c_int, w.DWORD,
                     c.c_void_p, c.c_void_p, c.c_void_p, c.c_void_p)
        extend = _bind(api, "SetEntriesInAclW", w.DWORD, w.DWORD, c.POINTER(_ExplicitAccess),
                       c.c_void_p, pointer)
        free = _bind(self._kernel, "LocalFree", c.c_void_p, c.c_void_p)
        descriptor, original, adjusted = c.c_void_p(), c.c_void_p(), c.c_void_p()
        flags = 4  # DACL_SECURITY_INFORMATION
        with _acl_lock(self._kernel, path):
            _status(get(str(path), 1, flags, None, None, c.byref(original), None, c.byref(descriptor)))
            try:
                if not original:
                    raise PermissionError("AppContainer grants require an existing file ACL")
                entry = _ExplicitAccess(mask, mode, inheritance, _Trustee(None, 0, 0, 0, self._package_sid))
                _status(extend(1, c.byref(entry), original, c.byref(adjusted)))
                _status(set_(str(path), 1, flags, None, None, adjusted, None))
            finally:
                if adjusted:
                    free(adjusted)
                free(descriptor)

    def start(self, argv, *, cwd, env, stdin, stdout, stderr, memory_bytes=None, max_processes=1, lpac=True):
        """Create suspended, attach to the cleanup job, then let the child run."""
        import msvcrt

        executable = _local_path(argv[0])
        cwd = _local_path(cwd)
        argv = [str(executable), *map(str, argv[1:])]
        app_data = str(self.profile)
        environment = _environment_block({
            "SYSTEMROOT": os.environ["SYSTEMROOT"], "LOCALAPPDATA": app_data,
            "APPDATA": app_data, "USERPROFILE": app_data, "TEMP": app_data, "TMP": app_data,
            **{key.upper(): value for key, value in env.items()},
        })
        kernel = self._kernel
        pointer = c.POINTER(c.c_void_p)
        size_pointer = c.POINTER(c.c_size_t)
        initialize = _bind(kernel, "InitializeProcThreadAttributeList", w.BOOL,
                           c.c_void_p, w.DWORD, w.DWORD, size_pointer)
        update = _bind(kernel, "UpdateProcThreadAttribute", w.BOOL, c.c_void_p, w.DWORD,
                       c.c_size_t, c.c_void_p, c.c_size_t, c.c_void_p, size_pointer)
        delete = _bind(kernel, "DeleteProcThreadAttributeList", None, c.c_void_p)
        current = _bind(kernel, "GetCurrentProcess", w.HANDLE)
        duplicate = _bind(kernel, "DuplicateHandle", w.BOOL, w.HANDLE, w.HANDLE, w.HANDLE,
                          pointer, w.DWORD, w.BOOL, w.DWORD)
        close = _bind(kernel, "CloseHandle", w.BOOL, w.HANDLE)
        create = _bind(kernel, "CreateProcessW", w.BOOL, w.LPCWSTR, w.LPWSTR, c.c_void_p,
                       c.c_void_p, w.BOOL, w.DWORD, c.c_void_p, w.LPCWSTR,
                       c.POINTER(_StartupInfoEx), c.POINTER(_ProcessInfo))
        resume = _bind(kernel, "ResumeThread", w.DWORD, w.HANDLE)
        terminate = _bind(kernel, "TerminateProcess", w.BOOL, w.HANDLE, w.UINT)
        _bind(kernel, "WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)
        _bind(kernel, "GetExitCodeProcess", w.BOOL, w.HANDLE, c.POINTER(w.DWORD))

        capabilities = _SecurityCapabilities(self._package_sid, None, 0, 0)
        opt_out = w.DWORD(1)  # PROCESS_CREATION_ALL_APPLICATION_PACKAGES_OPT_OUT
        no_children = w.DWORD(1)  # PROCESS_CREATION_CHILD_PROCESS_RESTRICTED
        handles = (w.HANDLE * 3)()
        child = _ProcessInfo()
        with ExitStack() as cleanup:
            for index, pipe in enumerate((stdin, stdout, stderr)):
                handle = c.c_void_p()
                source = msvcrt.get_osfhandle(pipe.fileno())
                _ok(duplicate(current(), source, current(), c.byref(handle), 0, True, 2))
                cleanup.callback(close, handle)
                handles[index] = handle.value

            settings = [(0x20002, handles), (0x20009, capabilities), (0x2000e, no_children)]
            if lpac:
                settings.append((0x2000f, opt_out))
            attributes_size = c.c_size_t()
            initialize(None, len(settings), 0, c.byref(attributes_size))
            if not attributes_size.value:
                raise c.WinError(c.get_last_error())
            attributes = c.create_string_buffer(attributes_size.value)
            _ok(initialize(attributes, len(settings), 0, c.byref(attributes_size)))
            cleanup.callback(delete, attributes)
            for attribute, value in settings:
                _ok(update(attributes, 0, attribute, c.byref(value), c.sizeof(value), None, None))

            info = _StartupInfoEx()
            info.info.size = c.sizeof(info)
            # Keep console inheritance available to DLL initialization, with SW_HIDE.
            info.info.flags = 0x101  # STARTF_USESTDHANDLES | STARTF_USESHOWWINDOW
            info.info.stdin, info.info.stdout, info.info.stderr = handles
            info.attributes = c.cast(attributes, c.c_void_p)
            flags = 0x00080000 | 0x00004000 | 0x00000400 | 0x00000004
            command = c.create_unicode_buffer(subprocess.list2cmdline(argv))
            _ok(create(str(executable), command, None, None, True, flags, environment,
                       str(cwd), c.byref(info), c.byref(child)))
            cleanup.callback(close, child.thread)
            job = None
            try:
                job = WindowsJob(child.pid, memory_bytes=memory_bytes, max_processes=max_processes)
                if resume(child.thread) == 0xffffffff:
                    raise c.WinError(c.get_last_error())
            except BaseException:
                try:
                    if job is not None:
                        job.terminate_and_wait()
                    else:
                        _ok(terminate(child.process, 1))
                        if kernel.WaitForSingleObject(child.process, 5000) != 0:
                            raise TimeoutError("Suspended process did not stop")
                except OSError as error:
                    raise ProcessCleanupUnconfirmed("Windows AppContainer launch teardown failed") from error
                finally:
                    if job is not None:
                        job.close()
                    close(child.process)
                raise
            process = SandboxProcess(kernel, child.process, job, child.pid, argv)
            self._resources.callback(process.close)
            return process


def _environment_block(env):
    if any(not isinstance(key, str) or not isinstance(value, str) or not key or
           "=" in key or "\0" in key or "\0" in value for key, value in env.items()):
        raise ValueError("Invalid AppContainer environment")
    entries = [f"{key}={value}" for key, value in sorted(env.items(), key=lambda entry: entry[0].upper())]
    return c.create_unicode_buffer("\0".join(entries) + "\0")


def _hresult_after_call(function, *args):
    _hresult(function(*args))


@contextmanager
def _acl_lock(kernel, path):
    create = _bind(kernel, "CreateMutexW", w.HANDLE, c.c_void_p, w.BOOL, w.LPCWSTR)
    wait = _bind(kernel, "WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)
    release = _bind(kernel, "ReleaseMutex", w.BOOL, w.HANDLE)
    close = _bind(kernel, "CloseHandle", w.BOOL, w.HANDLE)
    key = hashlib.sha256(os.path.normcase(path).encode("utf-8")).hexdigest()
    mutex = _ok(create(None, False, "Global\\FFA-AppContainerAcl-" + key))
    try:
        result = wait(mutex, 10_000)
        if result == 258:
            raise TimeoutError("Timed out waiting for the AppContainer file ACL")
        if result not in {0, 128}:  # WAIT_OBJECT_0 or WAIT_ABANDONED
            raise c.WinError(c.get_last_error())
        try:
            yield
        finally:
            _ok(release(mutex))
    finally:
        _ok(close(mutex))
