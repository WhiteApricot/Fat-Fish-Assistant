"""Trusted local DSH launch actions. Credentials stay in the OS user session."""
import argparse
from contextlib import ExitStack, contextmanager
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


class LLBotStartupError(RuntimeError):
    pass


def ensure_llbot(requested_port, installation, instance):
    from fat_fish_management import llbot_runtime as llbot
    from fat_fish_management.errors import Fault

    port, record = requested_port, {}
    if installation is not None:
        installation = installation.resolve(strict=True)
        record = llbot.launcher_record(installation)
        recorded = record.get("port")
        if type(recorded) is int and 1024 <= recorded <= 65535:
            port = recorded
    state = llbot.webui_state(port)
    if state == "bind_denied":
        if installation is None or not llbot.excluded_windows_port(port) or llbot.tracked_launcher(record):
            raise LLBotStartupError("llbot_port_blocked")
        port = llbot.available_loopback_port()
        state = llbot.webui_state(port)
    if state == "unexpected_http_service":
        raise LLBotStartupError("llbot_port_conflict")
    if state == "not_listening" and installation is not None:
        config = json.loads((installation / "installation.json").read_text(encoding="utf-8"))
        details = config.get("components", {}).get("llbot", {})

        def write_record(path, fields):
            pending = path.with_suffix(".pending")
            pending.write_text(json.dumps(fields), encoding="utf-8")
            pending.replace(path)

        try:
            llbot.launch(installation, details, port, write_record,
                            instance=instance)
        except Fault as error:
            if error.kind != "busy":
                raise LLBotStartupError("llbot_launch_failed") from error
            # Another official launch may already be starting.
    elif state == "not_listening":
        raise LLBotStartupError("llbot_unconfigured")
    deadline = time.monotonic() + 12
    while state in {"not_listening", "unverified"} and time.monotonic() < deadline:
        time.sleep(.4)
        state = llbot.webui_state(port)
    if state != "reachable":
        reason = {"unexpected_http_service": "llbot_port_conflict", "bind_denied": "llbot_port_blocked"}
        raise LLBotStartupError(reason.get(state, "llbot_unavailable"))
    return port


def desktop_health(instance, requested_port, installation, *, systemd=None):
    """Read process and connection evidence without changing service state."""
    from fat_fish_management import llbot_runtime as llbot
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
        recorded = llbot.launcher_record(installation).get("port")
        if type(recorded) is int and 1024 <= recorded <= 65535:
            port = recorded
    llbot_state = llbot.webui_state(port)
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
            "llbot": {"reachable": "ready", "not_listening": "offline", "bind_denied": "degraded",
                         "unexpected_http_service": "degraded"}.get(llbot_state, "unknown")}


def open_llbot(instance, port):
    open_loopback(f"http://127.0.0.1:{port}/")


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
    if unit != "ffa-llbot.service" and not re.fullmatch(r"fat-fish-core(?:@[a-z0-9_-]+)?\.service", unit):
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
        # A unit in the same user session can belong to an unrelated instance.
        panel = instance / "private/panel.json"
        if panel.is_file() and not panel.is_symlink():
            binding = json.loads(panel.read_bytes())
            if binding.get("unit") == unit and binding.get("llbotUnit") == "ffa-llbot.service":
                _systemctl("ffa-llbot.service", "start" if "qq" in desired else "stop")


@contextmanager
def _desktop_lock(instance, *, stopping=False):
    """Queue only a full stop behind a cold start, never retry the operation itself."""
    from fat_fish_management.lifecycle_lock import exclusive

    deadline = time.monotonic() + 120
    with ExitStack() as stack:
        while True:
            try:
                stack.enter_context(exclusive(instance, ".desktop-platform-lock"))
                break
            except RuntimeError:
                if not stopping or time.monotonic() >= deadline:
                    raise
                time.sleep(.25)
        yield


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=(*desktop_maintenance.ACTIONS, "bili-account", "plugin-feedback", "plugin-feedback-source", "plugin-feedback-apply", "plugin-feedback-dismiss", "plugin-dialog-on", "plugin-dialog-off", "plugin-tools-on", "plugin-tools-global", "plugin-tools-off", "plugin-reviews", "plugin-adapt", "plugin-draft-allow", "plugin-draft-deny", "plugin-analyze", "plugin-approve", "plugin-reject", "plugin-revoke", "mode-daily", "mode-developer", "start", "restart", "stop", "astrbot", "llbot", "llbot-stop", "llbot-start", "health"))
    parser.add_argument("--instance", required=True, type=Path)
    parser.add_argument("--systemd-unit")
    parser.add_argument("--llbot-port", type=int, default=3080)
    parser.add_argument("--llbot-root", type=Path)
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
    if args.action == "bili-account":
        from fat_fish_management.bili_account import handle
        return handle(instance)
    unit = args.systemd_unit
    if args.llbot_root is None and not unit and (instance.parent / "installation.json").is_file():
        args.llbot_root = instance.parent

    if unit is not None:
        if not sys.platform.startswith("linux") or not re.fullmatch(r"fat-fish-core(?:@[a-z0-9_-]+)?\.service", unit):
            raise ValueError("Invalid Linux service")
        if args.action in {"llbot-start", "llbot-stop"}:
            _systemctl("ffa-llbot.service", args.action.split("-")[1])
            return
        if args.action in {"astrbot", "llbot", "stop"}:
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
        print(json.dumps(desktop_health(instance, args.llbot_port, args.llbot_root, systemd=unit)))
        return
    if args.action in {"start", "restart", "stop"}:
        from fat_fish_management.connection_health import read_connection
        from fat_fish_management.desktop_platforms import read_selection, save_selection

        llbot_port = None
        result = None
        with _desktop_lock(instance, stopping=args.action == "stop"):
            if args.action == "stop":
                # The core must still be stoppable if platform settings or LLBot are damaged.
                stop(instance)
                if args.llbot_root:
                    from fat_fish_management.llbot_runtime import stop as stop_llbot
                    stop_llbot(args.llbot_root)
                return
            native, environment, status = read_selection(instance)
            desired = args.platform if args.select_platforms else status["enabled"]
            if len(desired) != len(set(desired)) or not set(desired) <= set(status["configured"]):
                raise ValueError("Invalid desktop platform selection")
            changed = set(desired) != set(status["enabled"])
            if process(instance) is not None and (args.action == "restart" or changed):
                stop(instance)
            if args.llbot_root and (args.action == "restart" or "qq" not in desired):
                from fat_fish_management.llbot_runtime import stop as stop_llbot
                stop_llbot(args.llbot_root)
            if changed:
                save_selection(instance, native, environment, desired, status["configured"])
            if "qq" in desired:
                try:
                    llbot_port = ensure_llbot(args.llbot_port, args.llbot_root, instance)
                except LLBotStartupError as error:
                    result = str(error)
                except (OSError, RuntimeError, ValueError):
                    result = "llbot_launch_failed"
            if process(instance) is None:
                start(instance, Path(sys.executable))
            if llbot_port is not None and not read_connection(instance).get("connected"):
                from fat_fish_management.llbot_runtime import wait_for_connection
                if not wait_for_connection(lambda: read_connection(instance), 8).get("connected"):
                    try:
                        open_llbot(instance, llbot_port)
                        result = "llbot_login"
                    except (OSError, RuntimeError, ValueError):
                        result = "llbot_unavailable"
        if args.action in {"start", "restart"}:
            print("DESKTOP_MEMORY:" + read_connection(instance).get("memory_status", "unknown"), flush=True)
        if result:
            print("DESKTOP_RESULT:" + result, flush=True)
        return
    if args.action in {"llbot-start", "llbot-stop", "llbot"}:
        with _desktop_lock(instance):
            if args.action == "llbot-stop":
                from fat_fish_management.llbot_runtime import stop as stop_llbot, webui_state
                if args.llbot_root is None:
                    raise LLBotStartupError("llbot_unconfigured")
                if not stop_llbot(args.llbot_root)["stopped"] and webui_state(args.llbot_port) != "not_listening":
                    raise LLBotStartupError("llbot_port_conflict")
            else:
                port = ensure_llbot(args.llbot_port, args.llbot_root, instance)
                if args.action == "llbot":
                    open_llbot(instance, port)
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
    except LLBotStartupError as error:
        print("DESKTOP_RESULT:" + str(error), flush=True)
        raise SystemExit(1)
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
        if isinstance(error, ValueError) and str(error).startswith("AstrBot 管理端口 "):
            print("DESKTOP_RESULT:dashboard_port", flush=True)
        raise SystemExit(1)
