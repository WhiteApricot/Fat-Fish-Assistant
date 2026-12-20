"""Windows settings companion. Only non-secret, structured projections cross the UI pipe."""
import asyncio
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from .client import Client
from .connection import endpoint, preferences, selected, tunnel, write_private
from .features import snapshot, configure
from .runtime import Runtime


def view(runtime, config, message="", show=False):
    data = snapshot(runtime.config, runtime.state)
    return dict(features=data["features"], revision=data["revision"], paused=runtime.paused,
                connected=runtime.connected, device=config["worker_id"], connection=selected(config),
                remotePort=urlsplit(config["url"]).port, message=message, show=show)


def change(runtime, config, filename, command):
    action = command.get("action")
    if action == "feature":
        result = configure(runtime.config, runtime.state, command["key"], command["enabled"], command["revision"])
        return "已更新设备权限。" if result["accepted"] else "状态有变动，请检查当前权限。"
    if action == "connection":
        if runtime.jobs:
            return "当前有任务正在运行，请先等待结束。"
        if json.loads(filename.read_text(encoding="utf-8-sig")) != config:
            return "配置已从外部更改，请重启后重试。"
        prefs = preferences(command["mode"], command["alias"], command["port"])
        new = dict(config, connection=prefs)
        endpoint(new)
        write_private(filename, new)
        return "reconnect"
    if action in ("pause", "resume", "shutdown"):
        from .local_status import control
        control(runtime.state, action)
        return "操作已提交。"
    return "无效操作。"


async def run_device(config, state, filename, token, *, tray, show):
    companion = None
    pending = None
    message = ""
    if tray:
        program = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        env = {k: v for k, v in os.environ.items()
               if k.upper() in {"SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERPROFILE", "LOCALAPPDATA",
                                "APPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "SYSTEMDRIVE", "PATH"}}
        companion = await asyncio.create_subprocess_exec(
            str(program), "-NoProfile", "-NonInteractive", "-STA", "-ExecutionPolicy", "RemoteSigned",
            "-File", str(Path(__file__).with_name("settings.ps1")), env=env, creationflags=0x08000000,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
    try:
        while True:
            runtime = Runtime(endpoint(config), state)
            worker = asyncio.create_task(Client(runtime, token).run())
            forward = asyncio.create_task(tunnel(config))
            restart = False
            try:
                if not companion:
                    await worker
                    return
                last = None
                while not worker.done():
                    if pending is None:
                        pending = asyncio.create_task(companion.stdout.readline())
                    done, _ = await asyncio.wait((worker, pending), timeout=.65,
                                                 return_when=asyncio.FIRST_COMPLETED)
                    if worker in done:
                        break
                    if pending in done:
                        line = pending.result()
                        pending = None
                        if not line:
                            raise RuntimeError("Work settings closed unexpectedly")
                        try:
                            message = change(runtime, config, filename, json.loads(line))
                        except (ValueError, OSError, AttributeError, TypeError, KeyError):
                            message = "未能保存，请检查端口、连接名称和当前授权。"
                        if message == "reconnect":
                            restart = True
                            break
                    flag = state / "show-settings"
                    if flag.is_file():
                        flag.unlink(missing_ok=True)
                        show = True
                    data = view(runtime, config, message, show)
                    if data != last or show:
                        companion.stdin.write(json.dumps(data).encode("ascii") + b"\n")
                        await companion.stdin.drain()
                        last = data
                    message, show = "", False
                if not restart:
                    await worker
                    return
            finally:
                worker.cancel()
                forward.cancel()
                await asyncio.gather(worker, forward, return_exceptions=True)
            config = json.loads(filename.read_text(encoding="utf-8-sig"))
            message = "连接设置已保存，正在重新连接。"
    finally:
        if pending:
            pending.cancel()
        if companion:
            companion.stdin.close()
            try:
                await asyncio.wait_for(companion.wait(), 3)
            except asyncio.TimeoutError:
                companion.terminate()
                await companion.wait()
