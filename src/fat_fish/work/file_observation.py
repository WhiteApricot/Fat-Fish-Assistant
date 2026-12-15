"""Coordinate a natural-language file request with the existing delivery ledger."""
import asyncio
import hashlib
import time

from fat_fish.commands.usage_mode import system_text
from fat_fish.communication.model import Outgoing

from .delivery import ACCEPTED_DELIVERY, resolve
from . import service as work_service


# Leave room for proposal validation and the response within the native tool timeout.
CHAT_WINDOW = 90
REASONS = {
    "rejected": "平台拒绝了这次文件发送。",
    "unknown": "平台没有返回可核验的发送回执，暂时无法确认文件是否发出。",
    "failed": "文件未能提交给平台，请核对连接或文件发送权限。",
    "missing": "未收到可核验的文件，请重新取件。",
    "pending": "文件的发送状态稍后确认。",
}


def delivery_state(runtime, room, row):
    key = hashlib.sha256(f"work:{row['id']}:{row['seq']}:True".encode()).hexdigest()
    state = runtime.outbound_state(room, key)
    if state in ACCEPTED_DELIVERY:
        return "submitted"
    if state in {"unknown", "uncertain"}:
        return "unknown"
    return "rejected" if state == "rejected" else "pending"


def status_text(evidence):
    filename = evidence.get("filename")
    label = f"「{filename}」" if filename else "文件"
    if evidence["file_delivery"] == "submitted":
        return f"{label}已提交发送。"
    reason = evidence.get("reason") or REASONS[evidence["file_delivery"]]
    return (f"已经找到{label}，" if filename else "") + reason


async def _late_receipt(service, runtime, task, deadline):
    # The original upload still owns the operation. Never replay it on timeout.
    while time.monotonic() < deadline:
        row = await asyncio.to_thread(service.store.get, task)
        if not row or row["state"] not in {"succeeded", "pending_submit", "submitted", "queued", "running", "paused"}:
            return
        if row["state"] == "succeeded":
            actor, room = await asyncio.to_thread(resolve, runtime, row)
            state = await asyncio.to_thread(delivery_state, runtime, room, row)
            if state == "pending":
                item = await asyncio.to_thread(service.store.pending_delivery, task)
                if not item:
                    return  # The normal text-only result was delivered.
                if item["issue"] == "revoked":
                    return
                if item["issue"] in {"failed", "uncertain"}:
                    state = "failed" if item["issue"] == "failed" else "unknown"
            if state != "pending":
                text = status_text({"file_delivery": state, "reason": REASONS.get(state)})
                operation = hashlib.sha256(f"work-file-status:{task}:{row['seq']}".encode()).hexdigest()
                await runtime.send(actor, room, Outgoing(system_text(f"电脑任务 {task[:8]} {text}")),
                                   operation, proactive=True, recheck=lambda: bool(resolve(runtime, row)))
                return
        await asyncio.sleep(1)


async def observe_file(service, runtime, row, message, allowed, evidence_for, progress):
    task = row["id"]
    started = time.monotonic() - max(0, time.time() - row["created"])
    evidence = None
    prompted = False
    service.observed_files.add(task)
    try:
        while await asyncio.to_thread(allowed):
            if evidence is None:
                evidence = await asyncio.to_thread(evidence_for, service, runtime, row, message)
                if evidence and "file_delivery" not in evidence:
                    return evidence if await asyncio.to_thread(allowed) else None
            state = "pending"
            if row["state"] == "succeeded":
                state = await asyncio.to_thread(delivery_state, runtime, message.conversation, row)
                if state == "pending":
                    item = await asyncio.to_thread(service.store.pending_delivery, task)
                    if item and item["issue"] == "revoked":
                        return None
                    if item and item["issue"] in {"failed", "uncertain"}:
                        state = "failed" if item["issue"] == "failed" else "unknown"
                    if not item and not evidence:
                        state = "missing"
            elapsed = time.monotonic() - started
            if state != "pending" or elapsed >= CHAT_WINDOW:
                await asyncio.to_thread(resolve, runtime, row)
                if not await asyncio.to_thread(allowed):
                    return None
                if state == "pending" and service.event:
                    service._schedule(_late_receipt(service, runtime, task, started + 1920))
                result = evidence or {"type": "project", "operation": "get", "task_id": task[:8], "state": row["state"]}
                result["file_delivery"] = state
                if state in REASONS:
                    result["reason"] = REASONS[state]
                return result
            if not prompted and elapsed >= work_service.PROGRESS_DELAY:
                prompted = True
                key = hashlib.sha256(f"work-progress:{task}".encode()).hexdigest()
                if not await asyncio.to_thread(runtime.outbound_state, message.conversation, key):
                    await progress()
            await asyncio.sleep(0.12 if elapsed < 10 else 0.5)
            if evidence is None:
                row = await asyncio.to_thread(service.store.get, task)
                if not row or row["source"] != message.event_id:
                    return None
        return None
    finally:
        service.observed_files.discard(task)
