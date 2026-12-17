"""Trusted local DSH launch actions. Credentials stay in the OS user session."""
import argparse
import json
import os
import re
from pathlib import Path
import subprocess
import shutil
import socket
import sys
import time

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fat_fish_management.desktop_platforms import runtime_environment
from fat_fish_management import desktop_maintenance


def open_loopback(url):
    from urllib.parse import urlsplit

    address = urlsplit(url)
    if address.scheme != "http" or address.hostname != "127.0.0.1" or address.username is not None:
        raise ValueError("Local management page required")
    if os.name == "nt":
        os.startfile(url)
    else:
        import webbrowser

        if not webbrowser.open(url):
            raise RuntimeError("No desktop browser available")


class SnowLumaStartupError(RuntimeError):
    pass


def ensure_snowluma(requested_port, installation):
    from fat_fish_management import snowluma
    from fat_fish_management.errors import Fault

    port, record = requested_port, {}
    if installation is not None:
        installation = installation.resolve(strict=True)
        record = snowluma.launcher_record(installation)
        recorded = record.get("port")
        if type(recorded) is int and 1024 <= recorded <= 65535:
            port = recorded
    state = snowluma.webui_state(port)
    if state == "bind_denied":
        if installation is None or not snowluma.excluded_windows_port(port) or snowluma.tracked_launcher(record):
            raise SnowLumaStartupError("snow_port_blocked")
        port = snowluma.available_loopback_port()
        state = snowluma.webui_state(port)
    if state == "unexpected_http_service":
        raise SnowLumaStartupError("snow_port_conflict")
    if state == "not_listening" and installation is not None:
        config = json.loads((installation / "installation.json").read_text(encoding="utf-8"))
        details = config.get("components", {}).get("snowluma", {})

        def write_record(path, fields):
            pending = path.with_suffix(".pending")
            pending.write_text(json.dumps(fields), encoding="utf-8")
            pending.replace(path)

        try:
            snowluma.launch(installation, details, port, write_record,
                            background_log=installation / "snowluma-desktop.log")
        except Fault as error:
            if error.kind != "busy":
                raise SnowLumaStartupError("snow_launch_failed") from error
            # Another official launch may already be starting.
    elif state == "not_listening":
        raise SnowLumaStartupError("snow_unconfigured")
    deadline = time.monotonic() + 12
    while state in {"not_listening", "unverified"} and time.monotonic() < deadline:
        time.sleep(.4)
        state = snowluma.webui_state(port)
    if state != "reachable":
        reason = {"unexpected_http_service": "snow_port_conflict", "bind_denied": "snow_port_blocked"}
        raise SnowLumaStartupError(reason.get(state, "snow_unavailable"))
    return port


def desktop_health(instance, requested_port, installation, *, systemd=None):
    """Read process and connection evidence without changing service state."""
    from fat_fish_management import snowluma
    from fat_fish_management.connection_health import read_connection
    from fat_fish_management.desktop_platforms import read_selection
    from fat_fish_management.manage import process

    writer = process(instance)
    protocol = read_connection(instance) if writer is not None else {}
    from fat_fish_management.components import communication_health
    core = communication_health(protocol)
    from fat_fish.commands.usage_mode import read_mode
    from fat_fish_management.plugin_overlay import review_summary
    port = requested_port
    if installation is not None:
        recorded = snowluma.launcher_record(installation).get("port")
        if type(recorded) is int and 1024 <= recorded <= 65535:
            port = recorded
    snow = None if systemd else snowluma.webui_state(port)
    dashboard = False
    if writer is not None:
        try:
            config = json.loads((instance / "data/cmd_config.json").read_text(encoding="utf-8-sig"))
            port_value = int(config["dashboard"]["port"])
            with socket.create_connection(("127.0.0.1", port_value), timeout=.3):
                dashboard = True
        except (OSError, ValueError, KeyError):
            pass
    env = dict(os.environ)
    runtime_environment(instance, env)
    profile = Path(env.get("FFA_BILI_WHALE_PROFILE_DIR") or ".")
    ffmpeg = shutil.which("ffmpeg", path=str(instance / "bin") + os.pathsep + env.get("PATH", ""))
    maintenance = desktop_maintenance.status(instance)
    if systemd and maintenance and _unit_state(systemd) != "inactive":
        maintenance.update(editable=False, rollback=False, upgrade=False)
    return {"maintenance": maintenance, "pid": writer.pid if writer else None, "dashboard": dashboard,
            "usage_mode": read_mode(instance / "private"),
            "plugin_review": review_summary(instance),
            "memory_status": core["memory_status"], "core_ready": core["core_ready"],
            "platforms": read_selection(instance)[2],
            "bili_data": profile.is_absolute() and profile.is_dir() and os.access(profile, os.W_OK),
            "bili_media": ffmpeg is not None,
            "qq": ("ready" if protocol.get("connected") is True else
                   "offline" if protocol.get("qq_online") is False else "unknown"),
            "snowluma": {"reachable": "ready", "not_listening": "offline", "bind_denied": "degraded",
                         "unexpected_http_service": "degraded"}.get(snow, "unknown")}


def _http_browser():
    """Resolve the same Windows HTTP association used by ShellExecute."""
    import ctypes
    from ctypes import wintypes

    query = ctypes.WinDLL("shlwapi").AssocQueryStringW
    query.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.LPCWSTR,
                      wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    query.restype = ctypes.c_long
    result = ctypes.create_unicode_buffer(32768)
    size = wintypes.DWORD(len(result))
    # ASSOCF_IS_PROTOCOL, ASSOCSTR_EXECUTABLE
    if query(0x1000, 2, "http", "open", result, ctypes.byref(size)) != 0:
        return None
    executable = Path(result.value)
    return str(executable) if executable.is_absolute() and executable.is_file() else None


def open_snowluma(instance, port):
    url = f"http://127.0.0.1:{port}/"
    credential = instance / "private/snowluma-console.dpapi"
    open_loopback(url)
    if os.name != "nt" or not credential.is_file():
        return
    browser = _http_browser()
    if not browser:
        return
    from fat_fish.core.local_credentials import _crypt

    password = _crypt(credential.read_bytes(), True).decode("utf-8")
    script = Path(__file__).with_name("snowluma_autofill.ps1")
    command = ["powershell.exe", "-NoProfile", "-NonInteractive", "-File", str(script),
               "-Port", str(port), "-BrowserPath", browser]
    try:
        subprocess.run(command, input=password, encoding="utf-8", stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=14, creationflags=subprocess.CREATE_NO_WINDOW)
    except subprocess.TimeoutExpired:
        return


def enroll_snowluma(instance, port):
    from getpass import getpass
    from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

    from fat_fish.core.local_credentials import _crypt

    class NoRedirect(HTTPRedirectHandler):
        def redirect_request(self, *_):
            raise ValueError("Unexpected SnowLuma login redirect")

    password = getpass("SnowLuma 控制台密码：")
    if not password or len(password) > 256:
        raise ValueError("Invalid console password")
    url = f"http://127.0.0.1:{port}/api/login"
    request = Request(url, data=json.dumps({"password": password}).encode(),
                      headers={"Content-Type": "application/json"})
    with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=8) as response:
        if response.geturl() != url or json.load(response).get("success") is not True:
            raise ValueError("SnowLuma did not accept this password")
    destination = instance / "private/snowluma-console.dpapi"
    pending = destination.with_suffix(".pending")
    pending.write_bytes(_crypt(password.encode("utf-8")))
    pending.replace(destination)
    print("SnowLuma 控制台密码已通过 Windows 加密保存。")


def _refresh_login(instance):
    """Ask locally only when the saved credential failed. Never collect it in DSH."""
    from fat_fish_management.dashboard_login import (
        DashboardLoginRequired, DashboardTwoFactorRequired, login_url, update_password,
    )
    dashboard = json.loads((instance / "data/cmd_config.json").read_text(encoding="utf-8-sig"))["dashboard"]
    port = int(dashboard["port"])
    if dashboard.get("host") != "127.0.0.1" or not 1 <= port <= 65535:
        raise ValueError("Local dashboard required")
    manual = f"http://127.0.0.1:{port}/"
    try:
        import tkinter as tk
        from tkinter import simpledialog, messagebox
    except ImportError:
        return manual
    try:
        root = tk.Tk()
    except tk.TclError:
        return manual
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        password = simpledialog.askstring(
            "肥鱼助手 · 更新 AstrBot 自动登录",
            f"本机 AstrBot（端口 {port}）保存的登录信息已失效。\n"
            f"请输入当前密码，账号为 {dashboard.get('username', 'astrbot')}。\n"
            "验证成功后由 Windows 加密保存。取消可改为网页登录。",
            parent=root, show="*")
        if not password:
            return manual
        try:
            result = update_password(instance, password)
        except DashboardLoginRequired:
            messagebox.showwarning("肥鱼助手", "密码未通过验证，未替换原凭据。请在网页中登录。", parent=root)
            return manual
        if isinstance(result, DashboardTwoFactorRequired):
            return result.url
        return login_url(instance, result)
    finally:
        root.destroy()


def _approval_error(exc):
    # Only return known, user-facing reasons. Never echo raw paths or credentials.
    if isinstance(exc, PermissionError):
        return "无法写入批准记录。请检查实例目录的写入权限和文件占用情况。"
    if isinstance(exc, RuntimeError) and str(exc) == "Instance is owned by another writer or maintenance operation":
        return "另一个操作正在更新插件，请等它结束后刷新审核列表，再试一次。"
    if isinstance(exc, ValueError):
        messages = {
            "请先查看本版本的风险说明，再明确选择接受风险并安装。":
                "没有收到本次风险确认。请在插件中心刷新后选择「我已了解风险，仍要安装」。",
            "插件或发行版本已改变，请重新安装以生成新请求": "插件或核心已更新，请回市场重新点安装。",
            "复核请求已失效": "这条申请已失效，请刷新列表并核对是否已安装。",
            "请在市场重新发起安装，先完成适配方案检查": "当前版本还缺少可用方案，请回市场重新点安装。",
            "命令别名须先完成复现、设置、隔离、组合与权限核验": "请先核对重名指令的改名方案并勾选确认。",
        }
        if str(exc) in messages:
            return messages[str(exc)]
    return "未能确认安装结果。请先核对已安装插件和审核列表，再决定是否重试。"


def _systemctl(unit, *options):
    if not re.fullmatch(r"fat-fish-core(?:@[a-z0-9_-]+)?\.service", unit):
        raise ValueError("Invalid service name")
    result = subprocess.run(["/usr/bin/systemctl", "--user", "--no-ask-password", *options, unit],
                            capture_output=True, text=True, timeout=100)
    if result.returncode:
        raise RuntimeError("Cannot manage user service")
    return result.stdout.strip()


def _unit_state(unit):
    return _systemctl(unit, "show", "--property=ActiveState", "--value")


def select_service_platforms(instance, unit, action, desired):
    """Never start the Linux worker directly or mutate a running instance."""
    from fat_fish_management.desktop_platforms import read_selection, save_selection
    from fat_fish_management.lifecycle_lock import exclusive
    from fat_fish_management.manage import process

    if action not in {"start", "restart"}:
        raise ValueError("Invalid service action")
    with exclusive(instance, ".desktop-platform-lock"):
        native, environment, status = read_selection(instance)
        if len(set(desired)) != len(desired) or not set(desired) <= set(status["configured"]):
            raise ValueError("Invalid platform selection")
        changed = set(desired) != set(status["enabled"])
        state = _unit_state(unit)
        if state not in {"active", "inactive"}:
            raise RuntimeError("Service not settled")
        if state == "active" and changed and action == "start":
            raise RuntimeError("Use restart to change running platforms")
        if state == "active" and action == "restart":
            _systemctl(unit, "stop")
        if changed:
            with exclusive(instance, ".start-lock"), exclusive(instance):
                if (_unit_state(unit) != "inactive" or process(instance)
                        or any((instance / "private" / name).exists() for name in
                               ("RUNNING", "DIRTY", "upgrade-journal.json", "MIGRATED-OUT.json"))):
                    raise RuntimeError("Clean shutdown required")
                native, environment, current = read_selection(instance)
                if current != status:
                    raise RuntimeError("Platform selection changed")
                save_selection(instance, native, environment, desired, current["configured"])
        _systemctl(unit, "start")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=(*desktop_maintenance.ACTIONS, "plugin-feedback", "plugin-feedback-source", "plugin-feedback-apply", "plugin-feedback-dismiss", "plugin-dialog-on", "plugin-dialog-off", "plugin-tools-on", "plugin-tools-global", "plugin-tools-off", "plugin-reviews", "plugin-adapt", "plugin-draft-allow", "plugin-draft-deny", "plugin-analyze", "plugin-approve", "plugin-reject", "plugin-revoke", "mode-daily", "mode-developer", "start", "restart", "stop", "astrbot", "snowluma", "snowluma-credential", "snowluma-start", "health"))
    parser.add_argument("--instance", required=True, type=Path)
    parser.add_argument("--systemd-unit")
    parser.add_argument("--snowluma-port", type=int, default=5099)
    parser.add_argument("--snowluma-root", type=Path)
    parser.add_argument("--select-platforms", action="store_true")
    parser.add_argument("--platform", action="append", default=[], choices=("qq", "lark", "bilibili"))
    parser.add_argument("--revision")
    parser.add_argument("--selection")
    parser.add_argument("--plugin")
    parser.add_argument("--sha256")
    parser.add_argument("--source-id")
    parser.add_argument("--tool-sha256")
    parser.add_argument("--accept-risk", action="store_true")
    parser.add_argument("--alias-verified", action="store_true")
    parser.add_argument("--refresh-login", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(root), str(root / "src")]
    from fat_fish_management.instance import require_verified_instance
    from fat_fish_management.manage import process, start, stop
    from fat_fish_management.dashboard_login import DashboardLoginRequired, DashboardTwoFactorRequired, login_url

    instance = args.instance.resolve(strict=True)
    require_verified_instance(instance)
    unit = args.systemd_unit
    if unit is not None:
        if not sys.platform.startswith("linux") or not re.fullmatch(r"fat-fish-core(?:@[a-z0-9_-]+)?\.service", unit):
            raise ValueError("Invalid Linux service")
        if args.action in {"astrbot", "snowluma", "snowluma-start", "snowluma-credential", "stop"}:
            raise ValueError("Unsupported user service operation")
        if args.action in {"start", "restart"}:
            if not args.select_platforms:
                raise ValueError("Missing platform selection")
            select_service_platforms(instance, unit, args.action, args.platform)
            return
    if args.action in desktop_maintenance.ACTIONS:
        if unit and _unit_state(unit) != "inactive":
            raise RuntimeError("Stop the core before maintenance")
        message = desktop_maintenance.apply(instance, args.action, args.revision, args.selection)
        if unit and args.action in {"release-upgrade", "release-rollback"}:
            from Linux import admin
            if instance == admin.INSTANCE:
                admin.sync_current()
        print(json.dumps({"ok": True, "message": message}))
        return
    if args.action.startswith("plugin-"):
        from fat_fish_management.plugin_review import action
        try:
            if args.action == "plugin-feedback":
                from fat_fish_management.plugin_feedback import submit
                problem = json.loads(sys.stdin.buffer.read(8193).decode("utf-8"))["problem"]
                payload = submit(instance, args.plugin or "", args.sha256 or "", problem)
            else:
                payload = action(instance, args.action, args.plugin, args.sha256, args.alias_verified, args.tool_sha256, source_id=args.source_id, accept_risk=args.accept_risk)
        except Exception as exc:
            payload = {"ok": False, "message": "复核未完成，请检查运行状态、版本摘要和核验记录。"
                       if args.action != "plugin-analyze" else "DeepSeek Harness 分析未完成，请检查模型服务和当前提案。"}
            if args.action == "plugin-approve":
                payload["message"] = _approval_error(exc)
            if args.action.startswith("plugin-feedback"):
                payload["message"] = "本次排查未完成。请检查问题中是否包含敏感信息、插件是否更新或模型是否可用。没有启用新方案。"
            if args.action == "plugin-dialog-on":
                payload["message"] = "未能生成或验证分流规则。请检查 DeepSeek Harness 连接并刷新插件列表后重试。"
        print(json.dumps(payload))
        return
    if args.action in {"mode-daily", "mode-developer"}:
        from fat_fish.commands.usage_mode import set_mode
        set_mode(instance / "private", args.action.split("-", 1)[1])
        return
    if args.action == "health":
        print(json.dumps(desktop_health(instance, args.snowluma_port, args.snowluma_root, systemd=unit)))
        return
    if args.action in {"start", "restart", "stop"}:
        from fat_fish_management.connection_health import read_connection
        from fat_fish_management.desktop_platforms import read_selection, save_selection
        from fat_fish_management.lifecycle_lock import exclusive

        snow_port = None
        result = None
        with exclusive(instance, ".desktop-platform-lock"):
            native, environment, status = read_selection(instance)
            desired = args.platform if args.select_platforms else status["enabled"]
            if len(desired) != len(set(desired)) or not set(desired) <= set(status["configured"]):
                raise ValueError("Invalid desktop platform selection")
            changed = set(desired) != set(status["enabled"])
            if args.action == "stop":
                if process(instance) is not None:
                    stop(instance)
                return
            if "qq" in desired:
                try:
                    snow_port = ensure_snowluma(args.snowluma_port, args.snowluma_root)
                except SnowLumaStartupError as error:
                    result = str(error)
                except (OSError, RuntimeError, ValueError):
                    result = "snow_launch_failed"
            if process(instance) is not None and (args.action == "restart" or changed):
                stop(instance)
            if changed:
                save_selection(instance, native, environment, desired, status["configured"])
            if process(instance) is None:
                start(instance, Path(sys.executable))
            if snow_port is not None and not read_connection(instance).get("connected"):
                from fat_fish_management.snowluma import wait_for_connection
                if not wait_for_connection(lambda: read_connection(instance), 8).get("connected"):
                    try:
                        open_snowluma(instance, snow_port)
                        result = "snow_login"
                    except (OSError, RuntimeError, ValueError):
                        result = "snow_unavailable"
        if args.action in {"start", "restart"}:
            print("DESKTOP_MEMORY:" + read_connection(instance).get("memory_status", "unknown"), flush=True)
        if result:
            print("DESKTOP_RESULT:" + result, flush=True)
        return
    if args.action == "snowluma-start":
        ensure_snowluma(args.snowluma_port, args.snowluma_root)
        return
    if args.action in {"snowluma", "snowluma-credential"}:
        if not 1 <= args.snowluma_port <= 65535:
            raise ValueError("Invalid SnowLuma port")
        if args.action == "snowluma-credential":
            enroll_snowluma(instance, args.snowluma_port)
        else:
            open_snowluma(instance, ensure_snowluma(args.snowluma_port, args.snowluma_root))
        return
    if process(instance) is None:
        raise RuntimeError("Start AstrBot before opening the dashboard")
    if args.refresh_login:
        open_loopback(_refresh_login(instance))
        return
    try:
        url = login_url(instance)
    except DashboardTwoFactorRequired as challenge:
        url = challenge.url
    except DashboardLoginRequired:
        if os.name == "nt":
            subprocess.Popen([sys.executable, "-B", "-X", "utf8", sys.argv[0], "astrbot",
                              "--instance", str(instance), "--refresh-login"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=subprocess.CREATE_NO_WINDOW)
            return
        port = int(json.loads((instance / "data/cmd_config.json").read_text(encoding="utf-8-sig"))["dashboard"]["port"])
        url = f"http://127.0.0.1:{port}/"
    open_loopback(url)


if __name__ == "__main__":
    try:
        main()
    except SnowLumaStartupError as error:
        print("DESKTOP_RESULT:" + str(error), flush=True)
        raise SystemExit(1)
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
        if isinstance(error, ValueError) and str(error).startswith("AstrBot 管理端口 "):
            print("DESKTOP_RESULT:dashboard_port", flush=True)
        raise SystemExit(1)
