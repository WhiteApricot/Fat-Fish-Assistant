"""Current Windows user's local-only task receipts and controls."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from uuid import UUID, uuid4


STATE_TEXT = {
    "queued": "排队中", "running": "正在执行", "waiting_input": "等待回答", "waiting_approval": "等待确认",
    "paused": "已暂停", "cancelling": "正在取消", "succeeded": "已完成", "failed": "执行失败",
    "cancelled": "已取消", "expired": "已过期", "interrupted": "已中断", "outcome_unknown": "结果待核对",
    "rejected": "设备拒绝了任务",
}
FAILURE_TEXT = {
    "target_missing": "未找到指定的文件、可见窗口或显示器。请核对目标。",
    "target_ambiguous": "找到多个符合登记条件的窗口。请关闭多余窗口后重试。",
    "target_busy": "目标当前不可用或正在被占用。请检查本机后重试。",
    "capture_timeout": "登记窗口抓图超时，请检查窗口是否响应。",
    "search_incomplete": "已达到搜索上限，请缩小项目或文件范围。",
    "target_changed": "目标在执行前后发生变化。请重新确认文件或窗口。",
    "target_unavailable": "当前无法读取指定目标。请检查文件格式、大小和访问权限。",
    "desktop_locked": "Windows 桌面当前不可用。请解锁或重新连接当前 Windows 会话。",
    "capture_unavailable": "无法获取屏幕画面。请检查显示器或目标窗口。",
    "invalid_capture_size": "目标画面尺寸超出支持范围。",
    "permission_denied": "当前账号或任务未获得该操作的权限。",
    "capability_unavailable": "本机尚未启用此能力，或目标不支持该操作。",
    "computer_use_unavailable": "官方 DeepSeek Harness 电脑操作服务不可用，请检查本机服务与应用配置。",
    "worker_paused": "Worker 已暂停接单。可使用 --resume 恢复。",
    "queue_full": "Worker 队列已满。请等待现有任务完成后重试。",
    "expired": "任务授权已过期。请重新发起。",
    "execution_timeout": "任务在规定时间内没有完成。",
    "outcome_unknown": "无法确认操作是否已经生效。请先检查本机结果。",
    "restarted_before_settlement": "Worker 重启前未能确认结果。请先检查本机结果。",
    "approval_denied": "操作未获批准。",
    "request_changed": "待确认的请求已变化。请以最新提示为准。",
    "request_expired": "回答或确认已过期。请重新发起任务。",
    "no_pending_request": "此任务当前没有等待回答或确认的请求。",
    "agent_execution_failed": "任务引擎没有完成本次请求。请查看本机 Worker 日志。",
    "engine_credentials_missing": "请在 DeepSeek Harness 应用的模型设置中配置 DeepSeek API 密钥。",
    "dsh_api_key_missing": "后台 DeepSeek Harness 没有可用的 DeepSeek API 密钥，请检查 Worker 凭据配置，无需重新登录桌面应用",
    "dsh_api_key_rejected": "DeepSeek 拒绝了后台 DeepSeek Harness 的 API 密钥，请检查 Worker 凭据配置",
    "engine_login_required": "后台 DeepSeek Harness 缺少 DeepSeek API 凭据。请检查 Worker 启动配置。",
    "engine_input_required": "DeepSeek Harness 原生任务需要互动，请在应用中查看对应工作区。",
    "engine_edit_scope_required": "该工作区尚未登记可编辑文件。",
    "engine_tool_limit": "任务已达到本机工具调用上限。",
    "engine_unavailable": "任务引擎未启用、缺少配置，或安装版本发生变化。",
    "codex_store_unavailable": "当前 Windows 用户的 Codex 商店安装不可用。请确认 Codex 已安装且更新已完成。",
    "codex_store_untrusted": "Windows 未能验证 Codex 商店安装或其签名。请检查 Microsoft Store 中的安装。",
    "native_app_unavailable": "暂时无法接入原生应用。请检查应用是否启动，以及本机接入配置。",
    "native_session_missing": "找不到原会话。请在对应桌面应用中核对。",
    "native_session_busy": "原会话有一轮尚未完成。请等该轮结束后重试。",
    "native_session_in_use": "原 Codex 会话仍被占用，本次未开始。请等写入方释放后引用失败回执重试，或明确要求新开会话",
    "native_session_read_failed": "Codex 未能读取原会话。请检查该会话能否在桌面应用中打开。",
    "native_session_history_failed": "Codex 未能读取原会话的最近一轮。请检查该会话的历史是否正常显示。",
    "native_session_resume_failed": "Codex 无法接续已找到的原会话。请检查桌面应用中的会话状态。",
    "invalid_proxy_configuration": "任务引擎的代理配置有误。请检查 Worker 启动环境。",
    "invalid_engine_event": "任务引擎的回执不完整。请检查引擎版本或本机日志。",
    "invalid_configuration": "Worker 配置有误。请核对配置文件和所登记的本机路径。",
    "invalid_argument": "任务参数有误。请核对命令格式和目标。",
    "invalid_agent_request": "任务引擎的请求参数有误。请核对工作区和任务模式。",
    "invalid_engine": "指定的任务引擎不受支持。",
    "artifact_missing": "本机已找不到该结果文件，可能已过期。",
    "artifact_invalid": "结果文件校验失败。请重新生成文件。",
    "artifact_conflict": "结果文件已发生变化。请重新生成文件。",
    "artifact_quota": "Worker 的结果存储空间不足。",
    "artifact_too_large": "文件或画面超出允许的大小。",
    "filename_too_long": "文件名过长。请缩短文件名后重试。",
    "name_conflict": "目标目录已存在同名文件。请换一个文件名。",
    "overwrite_unavailable": "目标位置当前不支持安全覆盖。可改用新文件名。",
    "render_failed": "本机未能显示动画。请查看 Worker 日志。",
    "script_failed": "已登记脚本执行失败。请查看任务输出。",
    "workspace_size_exceeded": "当前工作区超出隔离编辑的容量上限。",
    "unsupported_workspace_content": "工作区包含隔离编辑暂不支持的文件类型或链接。",
    "workspace_apply_failed": "未能应用补丁。请检查原工作区是否仍在相同提交且没有未提交改动。",
    "workspace_edit_failed": "未能生成可应用的补丁。请检查所登记的工作区。",
}


class LocalArgumentParser(argparse.ArgumentParser):
    def format_usage(self):
        return super().format_usage().replace("usage:", "用法:", 1)

    def format_help(self):
        return (super().format_help().replace("usage:", "用法:", 1)
                .replace("\noptions:\n", "\n选项:\n", 1)
                .replace("\npositional arguments:\n", "\n位置参数:\n", 1))

    def error(self, _message):
        self.exit(2, "命令参数有误。请使用 --help 查看用法。\n")


def output_format(parser):
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--json", action="store_true", help="输出供程序读取的 JSON")
    group.add_argument("--text", action="store_true", help="输出便于阅读的中文")


def wants_json(args):
    return args.json or (not args.text and not sys.stdout.isatty())


def failure_text(code):
    return FAILURE_TEXT.get(code if isinstance(code, str) else None, "暂时无法确认具体原因，请查看本机 Worker 日志。")


def _safe_text(value, limit):
    if not isinstance(value, str):
        return ""
    return " ".join("".join(c if c.isprintable() else " " for c in value[:limit]).split())


def _status(row):
    state = row.get("state")
    readable = STATE_TEXT.get(state, "状态待核对")
    event = row.get("event")
    event = event if isinstance(event, dict) else {}
    reason = failure_text(event.get("code")) if state in {"failed", "rejected", "expired", "outcome_unknown"} else ""
    return readable, reason


def format_recent(rows):
    if not rows:
        return "本机暂无任务记录。"
    lines = ["最近任务"]
    for row in rows:
        state, reason = _status(row)
        label = f"{row['task_id'][:8]}  {state}"
        lines.append(label + (f"  {reason}" if reason else ""))
    return "\n".join(lines)


def edit_result_text(result):
    if result.get("applied") is True:
        return "已将代码补丁应用到原工作区。"
    if isinstance(result.get("patch"), dict):
        if result.get("apply_error"):
            return "已生成代码补丁，未能应用到原工作区。"
        return "已生成代码补丁。"
    return "本轮未生成代码补丁。"


def _is_edit_result(result):
    if result.get("edit_workspace") is True or isinstance(result.get("patch"), dict):
        return True
    receipts = result.get("tool_receipts")
    return isinstance(receipts, list) and any(
        isinstance(item, dict) and item.get("tool") == "write_file" for item in receipts
    )


def format_task(row):
    status, reason = _status(row)
    lines = [f"任务编号：{row['task_id'][:8]}", f"状态：{status}"]
    if reason:
        lines.append(f"原因：{reason}")
    event = row.get("event")
    result = event.get("result") if isinstance(event, dict) else None
    if isinstance(result, dict):
        summary = edit_result_text(result) if _is_edit_result(result) else _safe_text(result.get("summary"), 1800)
        if summary:
            lines.append(f"结果：{summary}")
        artifact = result.get("artifact")
        if isinstance(artifact, dict) and (name := _safe_text(artifact.get("filename"), 255)):
            lines.append(f"结果文件：{name}")
        if row.get("state") in {"waiting_input", "waiting_approval"} and (prompt := _safe_text(result.get("prompt"), 1200)):
            lines.append(f"待处理：{prompt}")
    if row.get("engine") in {"codex", "dsh"} and (session := _safe_text(row.get("session_id"), 160)):
        label = "DeepSeek Harness" if row["engine"] == "dsh" else "Codex"
        lines.append(f"{label} 原生会话编号：{session}")
    return "\n".join(lines)


class TaskReferenceError(ValueError):
    pass


def resolve_task(state, value):
    if not re.fullmatch(r"[a-fA-F0-9]{8,31}", value):
        try:
            return str(UUID(value))
        except ValueError:
            raise TaskReferenceError("任务编号格式有误。请从回执或 --status 中复制 8 位短号。") from None
    database = state / "worker.sqlite3"
    prefix = "-".join(value[start:end].lower() for start, end in
                      ((0, 8), (8, 12), (12, 16), (16, 20), (20, 32)) if start < len(value))
    matches = []
    if database.is_file():
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            matches = db.execute("SELECT id FROM task WHERE id GLOB ? LIMIT 2",
                                 (prefix + "*",)).fetchall()
    if not matches:
        raise TaskReferenceError("没有找到本机任务。")
    if len(matches) > 1:
        raise TaskReferenceError("短号匹配多个任务。请使用 --status --json 核对编号，补充几位后重试（省略连字符）。")
    return str(UUID(matches[0][0]))


def history(state, *, task=None):
    database = state / "worker.sqlite3"
    if not database.is_file():
        return []
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        rows = (db.execute("SELECT id,state FROM task WHERE id=?", (task,)).fetchall() if task else
                db.execute("SELECT id,state FROM task ORDER BY rowid DESC LIMIT 20").fetchall())
        native = db.execute("SELECT 1 FROM sqlite_schema WHERE name='native_session'").fetchone()
        result = []
        for task, status in rows:
            row = {"task_id": task, "state": status}
            last = db.execute("SELECT data FROM event WHERE task_id=? ORDER BY seq DESC LIMIT 1",
                              (task,)).fetchone()
            if last:
                row["event"] = json.loads(last[0])
            if native:
                handoff = db.execute(
                    "SELECT engine,session_id,can_continue FROM native_session WHERE task_id=?",
                    (task,),
                ).fetchone()
                if handoff and handoff[2]:
                    row["engine"], row["session_id"] = handoff[:2]
            result.append(row)
        return result


def set_control_session(state, session):
    target = state / "local-control"
    target.mkdir(parents=True, exist_ok=True)
    active = target / "active"
    if session is None:
        active.unlink(missing_ok=True)
        return
    draft = target / (session + ".session")
    try:
        draft.write_text(session, encoding="ascii")
        draft.replace(active)
    finally:
        draft.unlink(missing_ok=True)


def _worker_has_lock(state):
    try:
        stream = (state / "worker.lock").open("r+b")
    except FileNotFoundError:
        return False
    with stream:
        if os.name == "nt":
            import msvcrt
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                return True
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
    return False


def control(state, action, task=None):
    if action not in {"pause", "resume", "stop", "shutdown"} or (action == "stop") != bool(task):
        raise ValueError("Invalid local worker action")
    if task is not None:
        task = resolve_task(state, task)
    target = state / "local-control"
    try:
        session = (target / "active").read_text(encoding="ascii")
        if str(UUID(session)) != session or not _worker_has_lock(state):
            raise ValueError("Worker 未运行")
    except FileNotFoundError:
        raise ValueError("Worker 未运行") from None
    key = str(uuid4())
    draft = target / (key + ".pending")
    try:
        with draft.open("x", encoding="utf-8") as stream:
            json.dump({"action": action, "session": session, "issued": time.monotonic_ns(),
                       **({"task_id": task} if task else {})}, stream)
        draft.rename(target / (key + ".json"))
    finally:
        draft.unlink(missing_ok=True)


def main():
    parser = LocalArgumentParser(description="查看和控制当前 Windows 用户的本机 Worker", add_help=False)
    parser.add_argument("-h", "--help", action="help", help="显示帮助后退出")
    parser.add_argument("--state", required=True, type=Path, help="Worker 本机数据目录")
    parser.add_argument("action", choices=("history", "pause", "resume", "stop", "shutdown"))
    parser.add_argument("task", nargs="?", metavar="任务编号")
    output_format(parser)
    args = parser.parse_args()
    if args.action == "history":
        try:
            rows = history(args.state)
        except (OSError, sqlite3.Error, ValueError):
            parser.exit(1, "无法读取本机任务记录。请检查 Worker 数据目录。\n")
        print(json.dumps(rows, ensure_ascii=True) if wants_json(args) else format_recent(rows))
    else:
        if args.json or args.text:
            parser.exit(2, "--json 和 --text 仅适用于查看任务记录。\n")
        try:
            control(args.state, args.action, args.task)
        except TaskReferenceError as exc:
            parser.exit(2, f"{exc}\n")
        except (OSError, sqlite3.Error, ValueError):
            parser.exit(1, "无法提交本机请求。请检查 Worker 是否正在运行，以及任务编号是否正确。\n")


if __name__ == "__main__":
    main()
