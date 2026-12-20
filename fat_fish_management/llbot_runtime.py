"""Acquire and guide the independent official LLBot installation."""
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import tempfile
import time
import zipfile

from fat_fish_management import windows
from fat_fish_management.components import communication_health
from fat_fish_management.dependencies import acquire, digest, external, load, unpack
from fat_fish_management.errors import Fault
from fat_fish_management.onebot_config import connection_fields

LOCK = 'llbot/windows-x64.json'
WEBUI_PORT = 3080
PROGRAM_FILES = ('bin/llbot/llbot.js', 'bin/llbot/package.json', 'bin/llbot/llbot-core.js',
                 'bin/llbot/llbot-manager.js', 'bin/llbot/webui/index.html')


def program_hashes(directory):
    # User state and installed protocol plugins are mutable, the shipped program is not.
    paths = []
    for root, dirs, files in os.walk(directory):
        parent = Path(root)
        if parent == directory / 'bin/llbot' and 'data' in dirs:
            dirs.remove('data')
        for child in dirs + files:
            path = parent / child
            if path.is_symlink() or getattr(path, 'is_junction', lambda: False)():
                raise ValueError('LLBot program path redirected')
        paths.extend(parent / name for name in files)
    if any(not (directory / name).is_file() for name in PROGRAM_FILES):
        raise ValueError('LLBot program files missing')
    return {p.relative_to(directory).as_posix(): digest(p) for p in sorted(paths)}


def release_path(root, destination):
    path = external(destination)
    if path == root or path.is_relative_to(root) or root.is_relative_to(path):
        raise Fault('read_only', '请选择与肥鱼助手安装目录独立的 LLBot 目录。')
    return path


def acquire_release(root, destination, cache, archive, offline, notify, write_json):
    if os.name != 'nt':
        raise Fault('incompatible', '此发行锁用于 Windows x64。')
    lock = load(LOCK)
    destination = release_path(root, destination)
    receipt_path = root / 'llbot-release.json'
    if destination.exists():
        receipt = json.loads(receipt_path.read_text(encoding='utf-8')) if receipt_path.is_file() else {}
        if not matching_release(destination, receipt, lock):
            raise Fault('read_only', '目标目录已存在且没有匹配的安装记录。请选择新的目录。')
        return destination

    notify('1/3', '校验 LLBot 官方发行资产')
    if archive is None:
        try:
            archive = acquire(lock, cache, offline, notify, official_release=True)
        except (OSError, RuntimeError, ValueError) as exc:
            raise Fault('failed', str(exc), '请检查官方发行页，或提供同版本的官方 ZIP 通过 --archive 离线安装。') from exc
    if not archive.is_file() or archive.stat().st_size != lock['size'] or digest(archive) != lock['sha256']:
        raise Fault('integrity', 'LLBot ZIP 的大小或 SHA256 与官方发行锁不符。')
    destination.parent.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(destination.parent).free < lock['size']:
        raise Fault('needs_input', 'LLBot 目标磁盘空间不足，无法暂存官方 ZIP。')
    # Copy the official archive into a unique stage and verify it again before
    # unpacking, since an externally selected ZIP can change after selection.
    with tempfile.TemporaryDirectory(prefix='.ffa-llbot-stage-', dir=destination.parent) as work:
        frozen = Path(work) / 'verified.zip'
        with archive.open('rb') as source, frozen.open('xb') as target:
            shutil.copyfileobj(source, target)
        if (frozen.stat().st_size != lock['size'] or digest(frozen) != lock['sha256']
                or not zipfile.is_zipfile(frozen)):
            raise Fault('integrity', 'LLBot ZIP 在校验期间变化或格式不正确，请重试。')
        with zipfile.ZipFile(frozen) as package:
            expanded = sum(entry.file_size for entry in package.infolist())
        if shutil.disk_usage(destination.parent).free < expanded:
            raise Fault('needs_input', 'LLBot 目标磁盘空间不足，无法解压官方 ZIP。')
        notify('2/3', '将官方原始文件解压到独立暂存目录')
        stage = Path(work) / 'release'
        unpack(frozen, stage)
        if not windows.llbot_launcher(stage, lock['version']):
            raise Fault('integrity', '发行包缺少正确的 Windows x64 Launcher 或发行元数据。')
        program = program_hashes(stage)
        notify('3/3', '激活已验证的独立官方目录')
        # Record provenance before activation so a completed rename is recoverable.
        write_json(receipt_path, {'path': str(destination), 'version': lock['version'],
                                  'sha256': lock['sha256'], 'program': program})
        if destination.exists():
            raise Fault('read_only', 'LLBot 目标目录在安装过程中出现，已停止。')
        stage.rename(destination)
    return destination


def matching_release(directory, receipt, lock):
    if (receipt.get('path') != str(directory) or receipt.get('version') != lock['version']
            or receipt.get('sha256') != lock['sha256']
            or not windows.llbot_launcher(directory, lock['version'])):
        return False
    try:
        return program_hashes(directory) == receipt.get('program')
    except (OSError, ValueError):
        return False


def check_port(port):
    if type(port) is not int or not 1024 <= port <= 65535:
        raise Fault('invalid', 'LLBot WebUI 端口必须在 1024 至 65535 之间。')
    return port


def webui_state(port):
    """Only check the public, loopback homepage. No login or private API calls."""
    check_port(port)
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=1)
    try:
        connection.request('GET', '/')
        response = connection.getresponse()
        body = response.read(65536)
        if response.status == 200 and (b'@luckylillia-dev/plugin-sdk/webui' in body or b'<title>LLBot</title>' in body):
            return 'reachable'
        return 'unexpected_http_service'
    except (OSError, http.client.HTTPException):
        # On Windows, filtered loopback can time out instead of refusing a
        # connection even on a free port. Verify ownership with an exclusive bind.
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
                    probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                probe.bind(('127.0.0.1', port))
        except OSError as error:
            return 'bind_denied' if getattr(error, 'winerror', None) == 10013 else 'unverified'
        return 'not_listening'
    finally:
        connection.close()


def excluded_windows_port(port):
    """Check the OS exclusion list before selecting another official launch port."""
    if os.name != 'nt':
        return False
    try:
        executable = Path(os.environ['SystemRoot']) / 'System32' / 'netsh.exe'
        result = subprocess.run([str(executable), 'interface', 'ipv4', 'show', 'excludedportrange', 'protocol=tcp'],
                                capture_output=True, timeout=4, creationflags=subprocess.CREATE_NO_WINDOW)
    except (KeyError, OSError, TimeoutError, subprocess.TimeoutExpired):
        return False
    if result.returncode:
        return False
    ranges = re.findall(rb'^\s*(\d+)\s+(\d+)\s*\*?\s*$', result.stdout, re.MULTILINE)
    return any(int(first) <= port <= int(last) for first, last in ranges)


def available_loopback_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(('127.0.0.1', 0))
        return check_port(probe.getsockname()[1])


def webui_url(port):
    return f'http://127.0.0.1:{check_port(port)}/'


def guidance(instance, port):
    try:
        endpoint, _ = connection_fields(instance)
    except (Fault, OSError, ValueError):
        endpoint = None
    return {'state': 'waiting_for_user', 'webui_url': webui_url(port),
            'reverse_websocket_url': endpoint,
            'steps': ['将 LLBot 客户端令牌保存到实例 private/llbot-auth.txt。',
                      '启动 LLBot，打开本机管理页设置密码，用机器人 QQ 扫码确认。',
                      '核对肥鱼助手运行总览中的机器人身份和 OneBot 连接。']}


def stop(root):
    record = launcher_record(root)
    stopped = windows.stop_llbot(record) if record else False
    if record:
        (root / 'llbot-launch.json').unlink(missing_ok=True)
    return {'stopped': stopped, 'already_in_requested_state': not stopped}


def launch(root, info, port, write_json, *, instance=None):
    check_port(port)
    if not info.get('installed'):
        raise Fault('needs_input', '请先获取并登记 LLBot 官方发行包。')
    path = release_path(root, Path(info['path']))
    lock = load(LOCK)
    receipt_path = root / 'llbot-release.json'
    receipt = json.loads(receipt_path.read_text(encoding='utf-8')) if receipt_path.is_file() else {}
    if not matching_release(path, receipt, lock):
        raise Fault('needs_input', '请从已校验的发行包安装，并核对安装目录。')
    record_path = root / 'llbot-launch.json'
    previous = launcher_record(root)
    if tracked_launcher(previous):
        raise Fault('busy', '上次打开的 LLBot Launcher 仍在运行。请完成官方界面操作或关闭旧窗口。')
    if webui_state(port) != 'not_listening':
        raise Fault('busy', 'LLBot WebUI 端口已被占用或无法确认。请先检查官方窗口和端口。')
    proc = windows.launch_llbot(path, lock['launcher'], port, instance=instance)
    try:
        created = windows.running_process_creation(proc.pid)
        if created is None:
            raise Fault('failed', 'LLBot 启动后立即退出。')
        write_json(record_path, {'pid': proc.pid, 'created': created, 'port': port, 'path': str(path)})
    except BaseException:
        if proc.poll() is None:
            proc.terminate()
        raise
    return {'state': 'waiting_for_user', 'webui_url': webui_url(port),
            'instruction': '请在 LLBot 管理页确认 QQ 登录。'}


def tracked_launcher(record):
    pid, created = record.get('pid'), record.get('created')
    return (type(pid) is int and pid > 0 and type(created) is int
            and windows.running_process_creation(pid) == created)


def launcher_record(root):
    marker = root / 'llbot-launch.json'
    return json.loads(marker.read_text(encoding='utf-8')) if marker.is_file() else {}


def status(root, port, protocol):
    launch_record = launcher_record(root)
    webui = webui_state(port)
    hints = {
        'not_listening': '查看LLBot 的协议确认和启动信息，或核对 WebUI 端口。',
        'unexpected_http_service': '此端口响应与 LLBot WebUI 不符，请检查端口占用。',
        'bind_denied': '无法绑定 LLBot 管理端口，请检查 Windows 的端口保留或占用。',
        'unverified': '暂时无法验证 WebUI，请检查官方窗口及回环设置。',
    }
    return {'webui': webui, 'webui_url': webui_url(port),
            'tracked_launcher_running': bool(tracked_launcher(launch_record)) if launch_record else None,
            'connection': communication_health(protocol), 'hint': hints.get(webui)}


def wait_for_connection(read_protocol, timeout):
    if type(timeout) is not int or not 1 <= timeout <= 180:
        raise Fault('invalid', '连接检查等待时间必须在 1 至 180 秒之间。')
    deadline = time.monotonic() + timeout
    while True:
        evidence = read_protocol()
        remaining = deadline - time.monotonic()
        if evidence.get('connected') is True or remaining <= 0:
            return evidence
        time.sleep(min(2, remaining))


def open_webui(port, timeout=0):
    url = webui_url(port)
    deadline = time.monotonic() + timeout
    while True:
        state = webui_state(port)
        if state == 'reachable':
            windows.open_llbot_webui(url)
            return {'opened': True, 'webui_url': url}
        if state == 'unexpected_http_service' or time.monotonic() >= deadline:
            break
        time.sleep(.5)
    raise Fault('needs_input', '尚未确认 LLBot 官方 WebUI 已就绪。',
                f'查看LLBot 管理页。官方界面地址为 {url}。')
