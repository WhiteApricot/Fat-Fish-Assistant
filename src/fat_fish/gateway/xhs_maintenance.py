"""Bounded administrative operations. Never execute arbitrary command text."""
import asyncio
import os
from pathlib import Path
import subprocess
import sys

from fat_fish.external_platform.xhs_auth import Unavailable
from fat_fish.external_platform.xhs_interaction_policy import fingerprint


def _manage(root, operation):
    script = Path(__file__).resolve().parents[3] / "scripts/services/xhs_runtime.py"
    if not script.is_file() or os.getenv("FFA_XHS_VENV"):
        raise Unavailable("此运行环境由宿主管理，请在部署端检查。")
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(script), operation, "--root", str(root.absolute())],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=240, check=True,
        )
    except (OSError, subprocess.SubprocessError):
        raise Unavailable("组件操作未确认。请在部署端核对依赖和安装状态。") from None
    return result.stdout.decode(errors="replace").strip().splitlines()[-1][:64]


async def maintain(service, args, owner):
    operation = {"check": "status", "install": "install", "repair": "repair",
                 "update": "upgrade", "rollback": "rollback"}.get(args)
    if not operation:
        return "请使用 /xhs runtime status、check、install、repair、update 或 rollback。"
    async with service.lock:
        if operation != "status" and service.enabled():
            return "维护前请先使用 /xhs disable 停用小红书。"
        async with service.requests:
            if not owner():
                raise PermissionError
            result = await asyncio.to_thread(_manage, service.root, operation)
            return f"小红书组件操作已完成（{result}）。账号授权需单独核验。"


def task_command(client, principal, message, words):
    """Resolve aliases only within the existing scoped ledgers."""
    from fat_fish.external_platform.xhs_interaction import InteractionLedger

    ledger = InteractionLedger(client.root / "xhs-interaction.sqlite3", client.account)
    scope = fingerprint(principal, message.conversation.storage_key)
    if words in ([], ["list"]):
        ids = [f"{action} {op}" for action in ("like", "favorite", "reply", "comment", "outsource")
               for op in ledger.pending_operations(action, scope)]
        return "当前会话待核验的互动\n" + ("\n".join(ids) or "暂无") + "\n笔记发布请用 /xhs publish status。"
    if len(words) != 2 or words[0] not in ("show", "cancel", "reconcile"):
        return "请使用 /xhs task list 或 /xhs task show|reconcile|cancel <任务号>。"
    verb, ident = words
    entry = ledger.operation(ident, scope)
    if not entry:
        return "该会话无对应的互动任务。"
    if verb == "cancel":
        if entry["action"] == "outsource" and ledger.cancel(ident, scope):
            return "已停止等待点点回复。已提交的评论不会撤回。"
        return "已提交的互动无法取消，结果未知时请先对账。"
    if verb == "show":
        from .xhs_interaction import STATES
        return STATES[entry["state"]]
    receipt = "comment" if entry["action"] == "reply" else entry["action"]
    return receipt, f"{receipt} reconcile {ident}"
