"""Windows interactive-session detection, registered windows, and screenshots."""

from contextlib import contextmanager
import ctypes
from ctypes import wintypes as w
import os
from pathlib import Path, PureWindowsPath
import shutil
import tempfile

from .policy import WorkError, share_region


class _WtsLevelOnePrefix(ctypes.Structure):
    _fields_ = [("session", ctypes.c_uint32), ("state", ctypes.c_int32), ("flags", ctypes.c_int32)]


class _WtsInfoData(ctypes.Union):
    # WTSINFOEX_LEVEL_W inherits the alignment of the LARGE_INTEGER members in level 1.
    _fields_ = [("level_one", _WtsLevelOnePrefix), ("_alignment", ctypes.c_int64)]


class _WtsInfoPrefix(ctypes.Structure):
    _fields_ = [("level", ctypes.c_uint32), ("data", _WtsInfoData)]


_WTS_SESSION_INFO_EX = 25
_WTS_ACTIVE = 0
_WTS_SESSIONSTATE_UNLOCK = 1


def _windows():
    if os.name != "nt":
        raise WorkError("capability_unavailable")
    return ctypes.WinDLL("user32", use_last_error=True)


@contextmanager
def physical_coordinates(api, context=-4):
    change = api.SetThreadDpiAwarenessContext
    change.argtypes, change.restype = (ctypes.c_void_p,), ctypes.c_void_p
    previous = change(ctypes.c_void_p(context))
    try:
        yield
    finally:
        if previous:
            change(previous)


def _unlocked_session_info(data, session):
    if not session or len(data) < ctypes.sizeof(_WtsInfoPrefix):
        return False
    information = _WtsInfoPrefix.from_buffer_copy(data)
    state = information.data.level_one
    return (information.level == 1 and state.session == session and state.state == _WTS_ACTIVE
            and state.flags == _WTS_SESSIONSTATE_UNLOCK)


def _interactive_session_unlocked():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    identify = kernel.ProcessIdToSessionId
    identify.argtypes, identify.restype = (w.DWORD, ctypes.POINTER(w.DWORD)), w.BOOL
    session = w.DWORD()
    if not identify(os.getpid(), ctypes.byref(session)) or not session.value:
        return False
    api = ctypes.WinDLL("wtsapi32", use_last_error=True)
    query = api.WTSQuerySessionInformationW
    query.argtypes = (w.HANDLE, w.DWORD, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(w.DWORD))
    query.restype = w.BOOL
    api.WTSFreeMemory.argtypes, api.WTSFreeMemory.restype = (ctypes.c_void_p,), None
    data, size = ctypes.c_void_p(), w.DWORD()
    if not query(None, session, _WTS_SESSION_INFO_EX, ctypes.byref(data), ctypes.byref(size)):
        return False
    try:
        length = ctypes.sizeof(_WtsInfoPrefix)
        return bool(data and size.value >= length and
                    _unlocked_session_info(ctypes.string_at(data, length), session.value))
    finally:
        api.WTSFreeMemory(data)


def _default_input_desktop(api):
    api.OpenInputDesktop.argtypes = (w.DWORD, w.BOOL, w.DWORD)
    api.OpenInputDesktop.restype = w.HANDLE
    api.CloseDesktop.argtypes = (w.HANDLE,)
    api.GetUserObjectInformationW.argtypes = (
        w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD, ctypes.POINTER(w.DWORD)
    )
    handle = api.OpenInputDesktop(0, False, 1)
    if not handle:
        return False
    try:
        buf, required = ctypes.create_unicode_buffer(256), w.DWORD()
        ok = api.GetUserObjectInformationW(handle, 2, buf, ctypes.sizeof(buf), ctypes.byref(required))
        return bool(ok and buf.value.casefold() == "default")
    finally:
        api.CloseDesktop(handle)


def _is_lock_screen_image(image, system_root):
    root = PureWindowsPath(system_root)
    return PureWindowsPath(image) in {
        root / "SystemApps" / "Microsoft.LockApp_cw5n1h2txyewy" / "LockApp.exe",
        root / "System32" / "LogonUI.exe",
    }


def _lock_screen_foreground(api):
    api.GetForegroundWindow.restype = w.HWND
    api.GetWindowThreadProcessId.argtypes = (w.HWND, ctypes.POINTER(w.DWORD))
    handle = api.GetForegroundWindow()
    if not handle:
        return False
    pid = w.DWORD()
    api.GetWindowThreadProcessId(handle, ctypes.byref(pid))
    if not pid.value:
        return False
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes, kernel.OpenProcess.restype = (w.DWORD, w.BOOL, w.DWORD), w.HANDLE
    kernel.CloseHandle.argtypes = (w.HANDLE,)
    kernel.QueryFullProcessImageNameW.argtypes = (w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD))
    kernel.GetSystemWindowsDirectoryW.argtypes = (w.LPWSTR, w.UINT)
    kernel.GetSystemWindowsDirectoryW.restype = w.UINT
    process = kernel.OpenProcess(0x1000, False, pid)
    if not process:
        return False
    try:
        image = ctypes.create_unicode_buffer(32768)
        size = w.DWORD(len(image))
        if not kernel.QueryFullProcessImageNameW(process, 0, image, ctypes.byref(size)):
            return False
        if os.path.basename(image.value).casefold() not in {"lockapp.exe", "logonui.exe"}:
            return False
        root = ctypes.create_unicode_buffer(512)
        length = kernel.GetSystemWindowsDirectoryW(root, len(root))
        return bool(0 < length < len(root) and _is_lock_screen_image(image.value, root.value))
    finally:
        kernel.CloseHandle(process)


def desktop_ready():
    api = _windows()
    return _interactive_session_unlocked() and _default_input_desktop(api) and not _lock_screen_foreground(api)


def host_status(state):
    ready = desktop_ready() if os.name == "nt" else False
    disk = shutil.disk_usage(state)
    return {"desktop_ready": ready, "free_bytes": disk.free}


def monitors():
    api = _windows()
    displays = {}

    class MonitorInfo(ctypes.Structure):
        _fields_ = [("size", w.DWORD), ("display", w.RECT), ("work", w.RECT),
                    ("flags", w.DWORD), ("device", w.WCHAR * 32)]

    callback_type = ctypes.WINFUNCTYPE(w.BOOL, w.HANDLE, w.HDC, ctypes.POINTER(w.RECT), w.LPARAM)
    api.GetMonitorInfoW.argtypes = (w.HANDLE, ctypes.POINTER(MonitorInfo))
    api.EnumDisplayMonitors.argtypes = (w.HDC, ctypes.c_void_p, callback_type, w.LPARAM)

    @callback_type
    def add(handle, dc, rect, data):
        info = MonitorInfo()
        info.size = ctypes.sizeof(info)
        if api.GetMonitorInfoW(handle, ctypes.byref(info)):
            if number := info.device.rsplit("DISPLAY", 1)[-1]:
                if number.isdecimal():
                    bounds = info.display
                    displays["display:" + number] = (bounds.left, bounds.top, bounds.right, bounds.bottom)
        return True

    with physical_coordinates(api):
        api.EnumDisplayMonitors(None, None, add, 0)
    return displays


def _window_records(*, title_filter=None, dynamic=False):
    """Inspect top-level identities only. Never focus, restore or capture a window here."""
    api = _windows()
    api.GetWindowTextW.argtypes = (w.HWND, w.LPWSTR, ctypes.c_int)
    api.GetWindowThreadProcessId.argtypes = (w.HWND, ctypes.POINTER(w.DWORD))
    api.IsWindowVisible.argtypes = (w.HWND,)
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype, k.OpenProcess.argtypes = w.HANDLE, (w.DWORD, w.BOOL, w.DWORD)
    k.CloseHandle.argtypes = (w.HANDLE,)
    k.QueryFullProcessImageNameW.argtypes = (w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD))
    matches = []
    callback_type = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    api.EnumWindows.argtypes = (callback_type, w.LPARAM)
    if dynamic:
        api.IsIconic.argtypes = (w.HWND,)
        dwm = ctypes.WinDLL("dwmapi", use_last_error=True)
        dwm.DwmGetWindowAttribute.argtypes = (w.HWND, w.DWORD, ctypes.c_void_p, w.DWORD)
        k.GetProcessTimes.argtypes = (w.HANDLE,) + (ctypes.POINTER(w.FILETIME),) * 4

    @callback_type
    def inspect(hwnd, _):
        title = ctypes.create_unicode_buffer(512)
        if not api.IsWindowVisible(hwnd) or not api.GetWindowTextW(hwnd, title, len(title)):
            return True
        if title_filter is not None and title.value != title_filter:
            return True
        if dynamic:
            cloaked = w.DWORD()
            if (api.IsIconic(hwnd) or len(title.value) >= len(title) - 1
                    or dwm.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
                    or cloaked.value):
                return True
        pid = w.DWORD()
        api.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        process = k.OpenProcess(0x1000, False, pid.value)
        if process:
            try:
                name = ctypes.create_unicode_buffer(32768)
                size = w.DWORD(len(name))
                if k.QueryFullProcessImageNameW(process, 0, name, ctypes.byref(size)):
                    identity = (hwnd, pid.value)
                    if dynamic:
                        times = [w.FILETIME() for _ in range(4)]
                        if not k.GetProcessTimes(process, *(ctypes.byref(v) for v in times)):
                            return True
                        identity += ((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime,)
                    matches.append((identity, name.value, title.value))
            finally:
                k.CloseHandle(process)
        return True

    if not api.EnumWindows(inspect, 0):
        raise WorkError("capture_unavailable")
    return matches


def window_candidates(query, aliases=()):
    if not query or len(query) > 200 or not query.isprintable():
        raise WorkError("invalid_argument")
    if not desktop_ready():
        raise WorkError("desktop_locked")
    query = query.casefold()
    if not isinstance(aliases, (tuple, list)) or len(aliases) > 2 or any(
            not isinstance(a, str) or not 2 <= len(a) <= 64 or a.strip() != a
            or not all(c.isalnum() or c in " ._+-" for c in a) or not any(c.isalnum() for c in a)
            or a.casefold() in {"desktop", "primary", "shared"} for a in aliases):
        raise WorkError("invalid_argument")
    alternate = {a.casefold() for a in aliases}
    apps, exact, translated, captions = [], [], [], []
    for identity, image, title in _window_records(dynamic=True):
        path = PureWindowsPath(image)
        row = {"title": title, "executable": image, "_binding": list(identity)}
        if query in {path.stem.casefold(), path.name.casefold()}:
            apps.append(row)
        elif query == title.casefold():
            exact.append(row)
        elif alternate.intersection((path.stem.casefold(), path.name.casefold())):
            translated.append(row)
        elif len(query) >= 2 and query in title.casefold():
            captions.append(row)
    return apps or exact or translated or captions


def _window(config, alias):
    spec = config.get("windows", {}).get(alias)
    if not isinstance(spec, dict) or not spec.get("title") or not spec.get("executable"):
        raise WorkError("target_missing", "unknown registered window")
    expected = Path(spec["executable"])
    if not expected.is_absolute():
        raise WorkError("invalid_configuration")
    binding = spec.get("_binding")
    matches = [identity[:2] for identity, image, _ in _window_records(
        title_filter=spec["title"], dynamic=binding is not None)
        if os.path.normcase(image) == os.path.normcase(str(expected))
        and (binding is None or tuple(binding) == identity)]
    if binding is not None and not matches:
        raise WorkError("target_changed")
    if len(matches) != 1:
        raise WorkError("target_ambiguous" if matches else "target_missing")
    return matches[0]


def _capture_window(config, alias):
    with physical_coordinates(_windows()):
        return _capture_physical_window(config, alias)


def _render_size(api, hwnd, physical):
    # PrintWindow draws in the target process's pixels, including virtualized DPI.
    context = api.GetWindowDpiAwarenessContext
    context.argtypes, context.restype = (w.HWND,), ctypes.c_void_p
    target = context(hwnd)
    if not target:
        raise WorkError("target_changed")
    rect = w.RECT()
    with physical_coordinates(api, target):
        if not api.GetWindowRect(hwnd, ctypes.byref(rect)):
            raise WorkError("target_changed")
    size = rect.right - rect.left, rect.bottom - rect.top
    if min(size) <= 0 or size[0] * size[1] > 24_000_000:
        raise WorkError("invalid_capture_size")
    if abs(size[0] * physical[1] - size[1] * physical[0]) > 2 * sum(physical):
        raise WorkError("target_changed")
    return size


def _capture_physical_window(config, alias):
    from PIL import Image
    api = _windows()
    hwnd, pid = _window(config, alias)
    api.GetWindowRect.argtypes = (w.HWND, ctypes.POINTER(w.RECT))
    api.GetWindowDC.argtypes, api.GetWindowDC.restype = (w.HWND,), w.HDC
    api.ReleaseDC.argtypes = (w.HWND, w.HDC)
    api.PrintWindow.argtypes = (w.HWND, w.HDC, w.UINT)
    api.IsIconic.argtypes = (w.HWND,)
    rect = w.RECT()
    if not api.GetWindowRect(hwnd, ctypes.byref(rect)) or api.IsIconic(hwnd):
        raise WorkError("target_busy")
    width, height = rect.right - rect.left, rect.bottom - rect.top
    if not 0 < width * height <= 24_000_000 or width <= 0 or height <= 0:
        raise WorkError("invalid_capture_size")
    physical = width, height
    width, height = _render_size(api, hwnd, physical)
    gdi = ctypes.WinDLL("gdi32", use_last_error=True)
    apis = {
        "CreateCompatibleDC": (w.HDC, (w.HDC,)),
        "CreateCompatibleBitmap": (w.HBITMAP, (w.HDC, ctypes.c_int, ctypes.c_int)),
        "SelectObject": (w.HGDIOBJ, (w.HDC, w.HGDIOBJ)),
        "DeleteObject": (w.BOOL, (w.HGDIOBJ,)),
        "DeleteDC": (w.BOOL, (w.HDC,)),
        "GetDIBits": (ctypes.c_int, (w.HDC, w.HBITMAP, w.UINT, w.UINT, ctypes.c_void_p, ctypes.c_void_p, w.UINT)),
    }
    for name, (rt, args) in apis.items():
        method = getattr(gdi, name)
        method.restype, method.argtypes = rt, args
    source = api.GetWindowDC(hwnd)
    memory = bitmap = original = None
    try:
        memory = gdi.CreateCompatibleDC(source)
        bitmap = gdi.CreateCompatibleBitmap(source, width, height)
        if not source or not memory or not bitmap:
            raise WorkError("capture_unavailable")
        original = gdi.SelectObject(memory, bitmap)
        if not api.PrintWindow(hwnd, memory, 2):
            raise WorkError("capture_unavailable")
        if _window(config, alias) != (hwnd, pid) or not desktop_ready():
            raise WorkError("target_changed")
        gdi.SelectObject(memory, original)
        original = None
        info = ctypes.create_string_buffer(40)
        import struct
        struct.pack_into("<IiiHH", info, 0, 40, width, -height, 1, 32)
        pixels = ctypes.create_string_buffer(width * height * 4)
        if gdi.GetDIBits(memory, bitmap, 0, height, pixels, info, 0) != height:
            raise WorkError("capture_unavailable")
        frame = Image.frombytes("RGB", (width, height), pixels, "raw", "BGRX")
        if frame.size == physical:
            return frame
        # Shared region coordinates remain physical. Never blend adjacent pixels.
        with frame:
            return frame.resize(physical, Image.Resampling.NEAREST)
    finally:
        if original:
            gdi.SelectObject(memory, original)
        if bitmap:
            gdi.DeleteObject(bitmap)
        if memory:
            gdi.DeleteDC(memory)
        if source:
            api.ReleaseDC(hwnd, source)


def capture(config, params, artifacts, *, shared_only=False):
    from PIL import ImageGrab
    if not desktop_ready():
        raise WorkError("desktop_locked")
    target = params.get("target", "primary")
    describe = params.get("describe", False)
    if not isinstance(target, str) or type(describe) is not bool or (describe and (shared_only or target != "primary")):
        raise WorkError("invalid_argument")
    if shared_only:
        authorize_spec = config.get("windows", {}).get(target, {})
        if authorize_spec.get("share_safe") is not True:
            raise WorkError("permission_denied")
        x, y, width, height = share_region(authorize_spec)
        with _capture_window(config, target) as original:
            if x + width > original.width or y + height > original.height:
                raise WorkError("target_changed")
            frame = original.crop((x, y, x + width, y + height))
    elif target.startswith("display:"):
        bbox = monitors().get(target)
        if bbox is None:
            raise WorkError("target_missing")
        frame = ImageGrab.grab(bbox=bbox, all_screens=True)
    elif target in {"primary", "desktop"}:
        frame = ImageGrab.grab(all_screens=target == "desktop")
    else:
        frame = _capture_window(config, target)
    with frame, tempfile.TemporaryDirectory() as temp:
        if not desktop_ready():
            raise WorkError("desktop_locked")
        # A bounded JPEG fits the existing QQ private image sender by design.
        frame.thumbnail((1440, 900))
        output = Path(temp) / "screen.jpg"
        frame.save(output, quality=74, optimize=True)
        if output.stat().st_size > 1024 * 1024:
            raise WorkError("artifact_too_large")
        if not desktop_ready():
            raise WorkError("desktop_locked")
        return {"artifact": artifacts.publish(output), "width": frame.width, "height": frame.height}
