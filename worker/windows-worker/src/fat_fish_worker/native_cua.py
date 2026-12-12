"""Windows UI Automation bound to the registered window, without global input."""
import asyncio
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path

from .device import _window, _windows, desktop_ready
from .engines import EngineError
from .scripts import run_process

ACTIONS = frozenset({"observe", "click", "type", "scroll"})


def _start_time(process_id):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    times = (ctypes.POINTER(wintypes.FILETIME),) * 4
    kernel.GetProcessTimes.argtypes = (wintypes.HANDLE, *times)
    handle = kernel.OpenProcess(0x1000, False, process_id)
    if not handle:
        raise EngineError("target_changed")
    try:
        values = [wintypes.FILETIME() for _ in range(4)]
        if not kernel.GetProcessTimes(handle, *(ctypes.byref(value) for value in values)):
            raise EngineError("target_changed")
        return (values[0].dwHighDateTime << 32) | values[0].dwLowDateTime
    finally:
        kernel.CloseHandle(handle)


def _session_id(process_id):
    function = ctypes.WinDLL("kernel32", use_last_error=True).ProcessIdToSessionId
    function.argtypes = (wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))
    function.restype = wintypes.BOOL
    identifier = wintypes.DWORD()
    if not function(process_id, ctypes.byref(identifier)):
        raise EngineError("target_changed")
    return identifier.value


def _active_session(session_id):
    api = ctypes.WinDLL("wtsapi32", use_last_error=True)
    query = api.WTSQuerySessionInformationW
    query.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.c_int,
                      ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.DWORD))
    query.restype = wintypes.BOOL
    api.WTSFreeMemory.argtypes = (ctypes.c_void_p,)
    api.WTSFreeMemory.restype = None
    result, size = ctypes.c_void_p(), wintypes.DWORD()
    if not session_id or not query(None, session_id, 8, ctypes.byref(result), ctypes.byref(size)):
        return False
    try:
        return bool(result and size.value >= ctypes.sizeof(ctypes.c_int) and
                    ctypes.cast(result, ctypes.POINTER(ctypes.c_int)).contents.value == 0)
    finally:
        api.WTSFreeMemory(result)


def _window_available(hwnd):
    api = _windows()
    api.IsWindowVisible.argtypes = (wintypes.HWND,)
    cloak = ctypes.WinDLL("dwmapi", use_last_error=True).DwmGetWindowAttribute
    cloak.argtypes = (wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD)
    cloak.restype = ctypes.c_long
    flags = wintypes.DWORD()
    return bool(api.IsWindowVisible(hwnd) and
                cloak(hwnd, 14, ctypes.byref(flags), ctypes.sizeof(flags)) == 0 and not flags.value)


def bind_window(window_config, context):
    if not context.live():
        raise EngineError("permission_denied")
    if os.name != "nt" or not desktop_ready():
        raise EngineError("desktop_locked")
    session_id = _session_id(os.getpid())
    if not _active_session(session_id):
        raise EngineError("desktop_locked")
    hwnd, pid = _window({"windows": {"bound": window_config}}, "bound")
    if _session_id(pid) != session_id:
        raise EngineError("target_changed")
    if not _window_available(hwnd):
        raise EngineError("target_busy")
    return hwnd, pid, _start_time(pid), session_id


async def execute_registered(window_config, action, args, context, *, expected_window=None):
    if action not in ACTIONS or not isinstance(args, dict) or not context.live():
        raise EngineError("permission_denied")
    allowed = {
        "observe": set(), "click": {"id"}, "type": {"id", "text"}, "scroll": {"id", "direction"},
    }[action]
    if set(args) != allowed:
        raise EngineError("invalid_argument")
    if action != "observe" and (not isinstance(args["id"], str) or not 0 < len(args["id"]) <= 180):
        raise EngineError("invalid_argument")
    if action == "type" and (not isinstance(args["text"], str) or len(args["text"]) > 4096):
        raise EngineError("invalid_argument")
    if action == "scroll" and args["direction"] not in {"up", "down"}:
        raise EngineError("invalid_argument")
    identity = bind_window(window_config, context)
    if expected_window is not None and expected_window != identity:
        raise EngineError("target_changed")
    hwnd, pid, start_time, session_id = identity
    if not context.live():
        raise EngineError("permission_denied")
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    script = Path(__file__).with_name("native_cua.ps1")
    request = {"handle": hwnd, "process_id": pid, "start_time": start_time, "session_id": session_id,
               "title": window_config["title"], "action": action, **args}
    data = json.dumps(request, ensure_ascii=True).encode("ascii")
    try:
        async with asyncio.timeout(12):
            result = await run_process([str(powershell), "-NoProfile", "-NonInteractive", "-STA",
                                        "-File", str(script)], cwd=script.parent,
                                       process_input=data, output_bytes=32768)
    except asyncio.CancelledError:
        if action != "observe":
            raise EngineError("outcome_unknown") from None
        raise
    except TimeoutError:
        raise EngineError("execution_timeout" if action == "observe" else "outcome_unknown") from None
    refused = {3: "target_changed", 4: "desktop_locked", 5: "target_busy", 6: "capability_unavailable"}
    if result["returncode"] in refused:
        raise EngineError(refused[result["returncode"]])
    if result["returncode"] != 0 or not context.live():
        raise EngineError("execution_error" if action == "observe" else "outcome_unknown")
    try:
        receipt = json.loads(result["stdout"].decode("utf-8-sig"))
    except (ValueError, UnicodeError):
        raise EngineError("execution_error" if action == "observe" else "outcome_unknown") from None
    await context.progress({"engine": "dsh", "stage": "computer_use", "action": action})
    return receipt
