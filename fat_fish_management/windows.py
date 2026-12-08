"""Windows platform boundary for the existing FFA workers and SnowLuma discovery."""
import json
import os
import platform
from pathlib import Path
import subprocess
import sys
import uuid

from fat_fish_management.dependencies import PROJECT, clean_environment, load
from fat_fish_management.errors import Fault

SCRIPTS = {
    'Install-Runtime.ps1': 'scripts/build/Install-Runtime.ps1',
    'Invoke-LocalModels.ps1': 'scripts/services/Invoke-LocalModels.ps1',
    'Check-Environment.ps1': 'scripts/diagnostics/Check-Environment.ps1',
}


def environment_checks():
    architecture_ok = os.name == 'nt' and platform.machine().lower() in {'amd64', 'x86_64'}
    yield dict(name='windows_x64', ok=architecture_ok, severity='error', detail=platform.platform(),
               hint='Use Windows x64 for this release.')
    if os.name != 'nt':
        return
    version = sys.getwindowsversion()
    yield dict(name='windows_version', ok=version.major >= 10, severity='error',
               detail=str(version), hint='Use Windows 10 or 11 x64.')
    import ctypes
    missing = []
    for name in ('VCRUNTIME140.dll', 'VCRUNTIME140_1.dll', 'MSVCP140.dll'):
        try:
            ctypes.WinDLL(str(Path(os.environ['SystemRoot']) / 'System32' / name))
        except OSError:
            missing.append(name)
    yield dict(name='microsoft_runtime', ok=not missing, severity='error', detail={'missing': missing},
               hint='See the official Microsoft x64 runtime in manifests/assets.json.')


def snowluma_launcher(directory, version):
    """Inspect the pinned official layout without reading user or runtime data."""
    if os.name != 'nt':
        return None
    lock = load('snowluma/windows-x64.json')
    if version != lock['version']:
        return None
    launcher = directory / lock['launcher']
    metadata = directory / 'release.json'
    if not launcher.is_file() or launcher.is_symlink() or not metadata.is_file() or metadata.is_symlink():
        return None
    try:
        release = json.loads(metadata.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not isinstance(release, dict) or release.get('version') != version or release.get('target') != 'win32-x64':
        return None
    return launcher


def powershell_path():
    if os.name != 'nt':
        raise Fault('incompatible', 'Windows service management requires Windows')
    return Path(os.environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'


def run_script(root, script, *args, json_output=False):
    executable = powershell_path()
    env = clean_environment()
    env['PSMODULEPATH'] = str(executable.parent / 'Modules')
    # Detached workers can inherit output handles. Wait for the script, not pipe EOF.
    log = root / 'logs' / (script + '-' + uuid.uuid4().hex + '.log')
    log.parent.mkdir(exist_ok=True)
    with log.open('wb') as stream:
        proc = subprocess.run(
            [str(executable), '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
             str(PROJECT / SCRIPTS[script]), *map(str, args)],
            stdout=stream, stderr=subprocess.STDOUT, env=env, creationflags=subprocess.CREATE_NO_WINDOW,
        )
    if proc.returncode:
        raise Fault('failed', script + ' failed', f'Inspect the private log: {log}')
    if json_output:
        output = log.read_text(encoding='utf-8-sig', errors='replace').strip()
        if output in {'True', 'False'}:
            return output == 'True'
        return json.loads(output)
    return {'completed': True}


def install_runtime(root, installer):
    return run_script(root, 'Install-Runtime.ps1', '-Installer', installer)


def model_service(root, action, instance, name, *, port=None):
    options = []
    if port is not None:
        options.extend(('-Port', port))
    return run_script(root, 'Invoke-LocalModels.ps1', '-Action', action.title(),
                      '-Runtime', instance, '-Component', name.title(), *options,
                      json_output=action == 'status')


def verify_environment(root, chat_python):
    options = ['-ChatPython', chat_python]
    return run_script(root, 'Check-Environment.ps1', *options)


def protect_private(path):
    executable = powershell_path()
    env = dict(os.environ, PSMODULEPATH=str(executable.parent / 'Modules'))
    proc = subprocess.run(
        [str(executable), '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
         str(PROJECT / 'scripts/process/Protect-Private.ps1'), '-Path', str(path)],
        env=env, capture_output=True, text=True, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if proc.returncode:
        raise RuntimeError('Private boundary protection failed: ' + proc.stderr.strip())


def ensure_no_build_writers(destination):
    executable = powershell_path()
    proc = subprocess.run(
        [str(executable), '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
         str(PROJECT / 'scripts/build/Assert-Build-Writers.ps1'),
         '-Destination', str(destination), '-ControllerPid', str(os.getpid())],
        capture_output=True, text=True, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if proc.returncode:
        raise RuntimeError('Cannot verify interrupted build writers; partial environment retained')
    if json.loads(proc.stdout.removeprefix('\ufeff'))['active_count']:
        raise RuntimeError('An interrupted build still has active Python workers; wait for it to exit before retry; nothing was moved')

def running_process_creation(pid):
    """Return the creation timestamp of a live Windows PID, without controlling it."""
    if os.name != 'nt':
        return None
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel.GetProcessTimes.argtypes = (wintypes.HANDLE, *(ctypes.POINTER(wintypes.FILETIME),) * 4)
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        if ctypes.get_last_error() == 87:
            return None
        raise Fault('busy', '无法核实先前的 SnowLuma Launcher 进程状态。')
    try:
        code = wintypes.DWORD()
        if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
            raise Fault('busy', '无法核实先前的 SnowLuma Launcher 进程状态。')
        if code.value != 259:
            return None
        times = [wintypes.FILETIME() for _ in range(4)]
        if not kernel.GetProcessTimes(handle, *(ctypes.byref(value) for value in times)):
            raise Fault('busy', '无法核实先前的 SnowLuma Launcher 启动时间。')
        creation = times[0]
        return (creation.dwHighDateTime << 32) | creation.dwLowDateTime
    finally:
        kernel.CloseHandle(handle)


def launch_snowluma(directory, launcher, port, *, background_log=None):
    if os.name != 'nt' or launcher != 'launcher.bat':
        raise Fault('incompatible', '需要 Windows 官方 launcher.bat。')
    executable = Path(os.environ['SystemRoot']) / 'System32' / 'cmd.exe'
    environment = {k: v for k, v in os.environ.items()
                   if not k.upper().startswith('SNOWLUMA_') and k.upper() not in {'NODE_OPTIONS', 'NODE_PATH'}}
    environment.update(PATH=str(directory) + os.pathsep + os.environ.get('PATH', ''),
                       PATHEXT='.EXE;.COM;.BAT;.CMD',
                       SNOWLUMA_WEBUI_HOST='127.0.0.1', SNOWLUMA_WEBUI_PORT=str(port),
                       SNOWLUMA_HOOK_AUTOLOAD='0')
    args = [str(executable), "/d", "/c", launcher]
    if background_log is None:
        return subprocess.Popen(args, cwd=directory, env=environment, creationflags=subprocess.CREATE_NEW_CONSOLE)
    with background_log.open("ab") as stream:
        return subprocess.Popen(args, cwd=directory, env=environment, stdin=subprocess.DEVNULL,
                                stdout=stream, stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW)


def open_snowluma_webui(url):
    if os.name != 'nt':
        raise Fault('incompatible', '此操作需要 Windows 浏览器。')
    os.startfile(url)


def copy_to_clipboard(value):
    if os.name != 'nt':
        raise Fault('incompatible', '此操作需要 Windows 剪贴板。')
    executable = Path(os.environ['SystemRoot']) / 'System32' / 'clip.exe'
    proc = subprocess.run([str(executable)], input=value.encode('ascii'), capture_output=True,
                          timeout=5, creationflags=subprocess.CREATE_NO_WINDOW)
    if proc.returncode:
        raise Fault('failed', '无法写入 Windows 剪贴板。')
