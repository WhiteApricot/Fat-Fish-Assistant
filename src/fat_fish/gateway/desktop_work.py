"""Owner-only desktop controls for the paired Windows Worker."""
import os
from pathlib import Path
import sqlite3
import subprocess
import threading
import time

from fat_fish.persona.chat_settings import LockedSetting
from fat_fish.work import effects

_lock = threading.Lock()


def launcher(private):
    home = Path(os.environ.get("FFA_WORK_APP_HOME") or private.parent.parent / "windows-worker-n04")
    program = Path(os.environ.get("FFA_WORK_APP_PROGRAM") or home / "program-remediation")
    return program / "Worker.ps1", home / "config.json", home / "state"


def local_running(gateway, directory):
    process = getattr(gateway, "_desktop_worker", None)
    if process is not None and process.poll() is None:
        return True
    # Windows denies reads of the byte locked by Worker.instance_lock.
    try:
        with (directory / "worker.lock").open("rb", buffering=0) as stream:
            try:
                stream.read(1)
            except PermissionError:
                # The CRT reports a locked byte as EACCES after a successful open.
                return True
    except FileNotFoundError:
        return False
    except OSError as exc:
        return None
    return False


def snapshot(gateway):
    service = getattr(gateway, "_work_service", None)
    if service is None:
        return {"status": "工作服务未启用", "effects": []}
    script, config, directory = launcher(gateway.path.parent)
    running = local_running(gateway, directory) if os.name == "nt" else False
    online = service.transport.link is not None
    worker_id = getattr(service.transport, "worker_id", None)
    try:
        busy = bool(worker_id and next(service.store.active_for(
            worker_id, include_unknown=False, pages=True), []))
    except sqlite3.Error:
        busy = None
    ready = os.name == "nt" and script.is_file() and config.is_file()
    if os.name != "nt":
        status = "Windows 设备已连接" if online else "等待 Windows 设备连接"
    else:
        status = ("设备已连接" if online else "本机已启动，等待连接" if running else
                  "找不到本机程序或配置" if not ready else
                  "本机进程已退出" if getattr(gateway, "_desktop_worker", None) else "设备未连接")
        if running is None:
            status += "，无法核验本机进程"
    if busy is None:
        status += "，任务状态未知"
    elif busy:
        status += "，任务处理中"
    try:
        state = effects.effect_settings(service)
    except sqlite3.Error:
        switches = []
    else:
        switches = [{"name": name, "label": label, "enabled": bool(state.get(name, True))}
                    for name, label in {"": "彩蛋总开关", **effects.EFFECT_SWITCHES}.items()]
    stop = os.name == "nt" and script.is_file() and running is True and busy is False
    report = getattr(service.transport, "settings_snapshot", None)
    settings = report() if online and callable(report) else None
    return {"status": status, "connected": online, "busy": busy,
            **({"settings": settings} if settings is not None else {}),
            "health": "ready" if online else "degraded" if running else "offline",
            "canStart": ready and running is False and not online,
            "canStop": stop, "canRestart": stop and ready, "effects": switches}


async def configure(gateway, command, still_owner):
    service = getattr(gateway, "_work_service", None)
    if not service:
        return LockedSetting("工作服务未启用。")
    _, _, key, state, revision = command
    if state not in {"on", "off"}:
        raise ValueError("Unsupported device switch")

    def allowed():
        return gateway._work_service is service and still_owner()

    if await service.transport.configure_feature(key, state == "on", revision, allowed):
        return "设备已确认功能开关变更。"
    return LockedSetting("设备未确认更改。请刷新状态并检查连接、设备配置和上级开关。")


def apply(gateway, command, still_owner):
    if command[1] not in {"start", "stop", "restart", "effects"}:
        raise ValueError("Unsupported local control")
    with _lock:
        if not still_owner():
            raise PermissionError("Owner changed")
        service = gateway._work_service
        if service is None:
            return "工作服务未启用。"
        if command[1] == "effects":
            return effects.manage(service, command[2:])
        state = snapshot(gateway)
        private = gateway.path.parent
        script, config, directory = launcher(private)
        argv = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                "-File", str(script)]
        if command[1] in ("stop", "restart"):
            if not state["canStop" if command[1] == "stop" else "canRestart"]:
                return "无法执行操作：" + state["status"]
            try:
                subprocess.run([*argv, "--state", str(directory), "--shutdown"], cwd=script.parent,
                               creationflags=subprocess.CREATE_NO_WINDOW, stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, check=True)
            except (OSError, subprocess.SubprocessError):
                return "关闭请求失败，请检查本机 Work APP。"
            deadline = time.monotonic() + 8
            while local_running(gateway, directory) is not False or service.transport.link is not None:
                if time.monotonic() >= deadline:
                    return "尚未确认本机 Work APP 退出，请刷新状态。"
                time.sleep(0.1)
            if command[1] == "stop":
                return "本机 Work APP 已关闭。"
            if not still_owner():
                raise PermissionError("Owner changed")
            state = snapshot(gateway)
        if not state["canStart"]:
            return state["status"]
        env = os.environ.copy()
        key = private / "deepseek-key.txt"
        try:
            if key.is_file():
                env["FFA_WORK_DEEPSEEK_API_KEY"] = key.read_text(encoding="utf-8-sig").strip()
            gateway._desktop_worker = subprocess.Popen(
                [*argv, "--config", str(config), "--state", str(directory)],
                cwd=script.parent, env=env, creationflags=subprocess.CREATE_NO_WINDOW,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, ValueError):
            return "启动失败，请检查本机程序和配置。"
        return "已启动本机 Work APP，等待设备连接。"
