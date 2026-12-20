"""Windows Worker command line and current-user device credential loader."""

import asyncio
from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import re
import sqlite3

from .local_status import (LocalArgumentParser, control, failure_text, format_recent, format_task, history,
                           output_format, resolve_task, TaskReferenceError, wants_json)
from .pairing import unprotect
from .policy import WorkError


@contextmanager
def instance_lock(state):
    state.mkdir(parents=True, exist_ok=True)
    with (state / "worker.lock").open("a+b") as stream:
        if not stream.tell():
            stream.write(b"\0")
            stream.flush()
        stream.seek(0)
        if os.name == "nt":
            import msvcrt
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise SystemExit("Worker 已在此数据目录中运行。") from exc
        else:
            import fcntl
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise SystemExit("Worker 已在此数据目录中运行。") from exc
        yield


def device_token(config):
    if config.get("test_mode") is True and isinstance(config.get("token"), str):
        return config["token"]
    encrypted = Path(config["token_dpapi_path"]).read_bytes()
    return unprotect(encrypted).decode("utf-8").strip()


def main():
    parser = LocalArgumentParser(prog="Worker.ps1", description="肥鱼助手 Windows Worker", add_help=False)
    parser.add_argument("-h", "--help", action="help", help="显示帮助后退出")
    parser.add_argument("--config", type=Path, help="Worker 配置文件")
    parser.add_argument("--state", type=Path, help="Worker 本机数据目录")
    action = parser.add_mutually_exclusive_group()
    parser.add_argument("--no-tray", action="store_true", help="仅运行工作端，不显示托盘")
    action.add_argument("--settings", action="store_true", help="打开设备设置，关闭窗口后继续在托盘运行")
    action.add_argument("--device-request", type=Path, help="为新配置生成远程设备配对请求")
    action.add_argument("--device-response", type=Path, help="导入通过可信渠道取得的远程配对回执")
    action.add_argument("--status", action="store_true", help="查看最近任务列表")
    action.add_argument("--show", metavar="8位短号或完整编号", help="查看本机任务详情")
    action.add_argument("--open", metavar="8位短号或完整编号", help="打开 Codex 线程或显示 DeepSeek Harness 会话编号")
    action.add_argument("--pause", action="store_true", help="暂停接单")
    action.add_argument("--resume", action="store_true", help="继续接单")
    action.add_argument("--stop", metavar="8位短号或完整编号", help="请求取消本机任务")
    action.add_argument("--shutdown", action="store_true", help="请求停止 Worker")
    action.add_argument("--pair", type=Path, metavar="邀请文件", help="导入一次性配对邀请")
    action.add_argument("--storage", action="store_true", help="查看本机文件占用")
    action.add_argument("--cleanup", action="store_true", help="预览过期报告")
    parser.add_argument("--confirm", action="store_true", help="确认清理过期报告")
    output_format(parser)
    args = parser.parse_args()
    if args.confirm and not args.cleanup:
        parser.exit(2, "--confirm 仅可用于 --cleanup。\n")
    if (args.json or args.text) and not (args.storage or args.cleanup or args.status or args.show is not None):
        parser.exit(2, "--json 和 --text 仅适用于 --status 或 --show。\n")
    if args.device_request or args.device_response:
        if not args.config:
            parser.exit(2, "请使用 --config 指定新设备的配置路径。\n")
        from .connection import complete, request
        try:
            if args.device_request:
                request(args.config, args.device_request)
                print("已生成配对请求。请在十分钟内通过可信连接交给实例管理员并导入回执。")
            else:
                complete(args.config, args.device_response)
                print("配对已完成。请在设备设置中选择连接方式。")
        except (ValueError, OSError, AttributeError, TypeError, KeyError):
            parser.exit(1, "配对失败。请检查文件、有效期和设备配置，不能覆盖现有配对。\n")
        return
    if args.pair:
        if not args.config:
            parser.exit(2, "导入配对邀请时，请使用 --config 指定 Worker 配置文件。\n")
        from .pairing import redeem
        try:
            redeem(args.pair, args.config)
        except OSError:
            parser.exit(1, "配对失败。请检查邀请文件原路径、配置路径和当前 Windows 用户的文件权限。\n")
        except ValueError:
            parser.exit(1, "无法使用该配对邀请。请核对来源和有效期，必要时从肥鱼助手重新生成邀请。\n")
        print("已导入配对邀请。")
        return
    if not args.state:
        parser.exit(2, "请使用 --state 指定 Worker 本机数据目录。\n")
    try:
        state = args.state.resolve()
    except (OSError, RuntimeError, ValueError):
        parser.exit(1, "无法访问 Worker 本机数据目录。请检查 --state 指定的路径。\n")
    if args.storage or args.cleanup:
        from .retention import inventory
        try:
            config = json.loads(args.config.read_text(encoding="utf-8-sig")) if args.config else {}
            days = config.get("result_retention_days", 30)
            if args.confirm:
                with instance_lock(state):
                    rows = inventory(state, days, delete=True)
            else:
                rows = inventory(state, days)
        except (OSError, sqlite3.Error, ValueError, AttributeError):
            parser.exit(1, "无法检查文件，请核对配置和数据目录。\n")
        if wants_json(args):
            print(json.dumps(rows, ensure_ascii=False))
        else:
            for row in rows:
                print((row["task"] or "")[:8], row["path"], row["bytes"], row["last"], row["reason"])
            if args.cleanup and not args.confirm:
                print("仅预览。停止 Worker 后加 --confirm 才会删除已过期报告。")
        return
    if args.status:
        try:
            rows = history(state)
        except (OSError, sqlite3.Error, ValueError):
            parser.exit(1, "无法读取本机任务记录。请核对 Worker 数据目录。\n")
        if wants_json(args):
            print(json.dumps([{"task_id": row["task_id"], "state": row["state"]} for row in rows], ensure_ascii=False))
        else:
            print(format_recent(rows))
        return
    if args.show is not None or args.open is not None:
        task = args.show if args.show is not None else args.open
        try:
            rows = history(state, task=resolve_task(state, task))
        except TaskReferenceError as exc:
            parser.exit(2, f"{exc}\n")
        except (OSError, sqlite3.Error, ValueError):
            parser.exit(1, "无法读取本机任务记录。请核对 Worker 数据目录。\n")
        if not rows:
            parser.exit(1, "没有找到本机任务。\n")
        row = rows[0]
        engine, session = row.get("engine"), row.get("session_id")
        if args.show is not None:
            print(json.dumps(row, ensure_ascii=False, indent=2) if wants_json(args) else format_task(row))
        elif not isinstance(session, str) or not re.fullmatch(r"[0-9a-zA-Z-]{1,160}", session):
            parser.exit(1, "此任务没有可接续的原生会话。\n")
        elif engine == "codex":
            if os.name != "nt":
                parser.exit(1, "请在已安装 Codex 应用的 Windows 电脑上打开会话。\n")
            from .codex import desktop_url
            try:
                os.startfile(desktop_url(session))
            except (OSError, WorkError):
                parser.exit(1, "Windows 无法打开此 Codex 会话。请检查 Codex 应用是否已安装并能正常启动。\n")
            print("已请求 Windows 打开原 Codex 会话。")
        elif engine == "dsh":
            print(f"DeepSeek Harness 原生会话编号：{session}\n请在应用的已登记工作区中打开该会话。")
        else:
            parser.exit(1, "此任务没有可接续的原生会话。\n")
        return
    controls = {"pause": "暂停接单", "resume": "恢复接单", "stop": "取消任务", "shutdown": "停止 Worker"}
    for local, label in controls.items():
        if getattr(args, local):
            try:
                control(state, local, args.stop)
            except TaskReferenceError as exc:
                parser.exit(2, f"{exc}\n")
            except (OSError, sqlite3.Error, ValueError):
                parser.exit(1, f"无法提交{label}请求。请检查 Worker 是否正在运行，以及任务编号是否正确。\n")
            print(f"已提交{label}请求。")
            return
    if not args.config:
        parser.exit(2, "启动 Worker 时，请使用 --config 指定 Worker 配置文件。\n")
    try:
        config = json.loads(args.config.read_text(encoding="utf-8-sig"))
    except OSError:
        parser.exit(1, "无法读取 Worker 配置文件。请检查路径和文件权限。\n")
    except (UnicodeError, ValueError):
        parser.exit(1, "Worker 配置格式有误。请检查 JSON 文件内容和编码。\n")
    if not isinstance(config, dict):
        parser.exit(1, "Worker 配置必须是 JSON 对象。\n")
    if args.settings:
        from .local_status import _worker_has_lock
        if _worker_has_lock(state):
            (state / "show-settings").touch()
            return
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        with instance_lock(state):
            try:
                token = device_token(config)
            except (KeyError, OSError, ValueError, TypeError):
                parser.exit(1, "无法读取 Worker 配对凭据。请在配对时使用的 Windows 用户下运行，或重新配对。\n")
            if not token:
                parser.exit(1, "Worker 缺少配对凭据。请先完成配对。\n")
            from .desktop import run_device
            asyncio.run(run_device(config, state, args.config.resolve(), token,
                                    tray=os.name == "nt" and not args.no_tray and config.get("test_mode") is not True,
                                    show=args.settings))
    except KeyboardInterrupt:
        pass
    except WorkError as error:
        parser.exit(1, f"Worker 无法继续运行。{failure_text(error.code)}\n")
    except (KeyError, OSError, ValueError, TypeError, sqlite3.Error):
        parser.exit(1, "Worker 无法启动或继续运行。请检查配置文件、本机数据目录和访问权限。\n")


if __name__ == "__main__":
    main()
