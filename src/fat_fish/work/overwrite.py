"""Prepare a QQ file replacement against the exact current Windows file."""
import asyncio
import hashlib
import json
import re
from uuid import uuid4

from fat_fish.communication.model import MessageEvent

from .approvals import send_preview
from .delivery import resolve
from .protocol import ARTIFACT_LIMIT, CHUNK_LIMIT, uuid_text
from .security import Requester
from .service import Origin


def replacement(service, row):
    if row["role"] != "owner" or row["action"] != "file.stat" or row["state"] != "succeeded":
        return None
    upload = service.store.overwrite_upload(row["id"])
    target = json.loads(row["result"] or "null")
    requested = json.loads(row["params"])
    if upload is None or not isinstance(target, dict) or target.get("filename") != requested["path"]:
        return None
    ident, filename = upload.get("artifact_id"), upload.get("filename")
    try:
        path = service.upload_root / uuid_text(ident)
    except ValueError:
        return None
    if (filename != target["filename"] or upload.get("path") != str(path)
            or any(type(size) is not int or not 0 <= size <= ARTIFACT_LIMIT
                   for size in (upload.get("size"), target.get("size")))
            or any(not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                   for digest in (target.get("sha256"), target.get("target_identity"), upload.get("sha256")))
            or not path.is_file()):
        return None
    approval = (row["id"], row["worker_id"], requested["root"], filename, target["sha256"],
                target["target_identity"], ident, upload["sha256"])
    return approval, target, upload


async def preview_overwrite(service, runtime, pending_actions, row, *, preview_id=None):
    async with service.task_lock(row["id"]):
        current = await asyncio.to_thread(replacement, service, row)
        if current is None:
            return "没有可确认的覆盖任务，请随命令重新附上文件。"
        actor, room = await asyncio.to_thread(resolve, runtime, row)
        message = MessageEvent(room, actor, preview_id or row["id"], 0.0, "")
        admission = await asyncio.to_thread(runtime.authorize, message)
        if Requester.from_admission(admission, message).role != "owner":
            raise PermissionError("Work permission denied")
        args, _, _ = current
        body = (f"覆盖文件：{args[3]}\n"
                f"目标路径：{args[2]}\\{args[3]}\n"
                "请发送 /confirm 覆盖，或发送 /cancel 保留当前文件。")
        return await send_preview(runtime, pending_actions, message, admission, "work-overwrite", args, body)


def _copy_verified_upload(service, upload):
    ident = str(uuid4())
    source = service.upload_root / uuid_text(upload["artifact_id"])
    destination = service.upload_root / ident
    digest, total = hashlib.sha256(), 0
    try:
        with source.open("rb") as incoming, destination.open("xb") as outgoing:
            while block := incoming.read(CHUNK_LIMIT):
                total += len(block)
                if total > upload["size"]:
                    raise ValueError("Replacement attachment changed")
                digest.update(block)
                outgoing.write(block)
        if total != upload["size"] or digest.hexdigest() != upload["sha256"]:
            raise ValueError("Replacement attachment changed")
    except (OSError, ValueError):
        destination.unlink(missing_ok=True)
        raise
    return {**upload, "artifact_id": ident, "path": str(destination)}


async def decide_overwrite(service, runtime, message, admission, pending, *, approved):
    from .commands import submission_receipt

    if not approved:
        return "已取消覆盖，电脑上的文件未变更。"
    requester = Requester.from_admission(admission, message)
    if service is None or requester.role != "owner":
        raise PermissionError("Work permission denied")
    task, worker, root, filename, old_digest, target_identity, _, _ = pending
    async with service.task_lock(task):
        row = await service.owned(requester, task)
        current = await asyncio.to_thread(replacement, service, row)
        if current is None or current[0] != pending:
            return "覆盖预览已变化或过期，请重新发起。"
        link = service.transport.link
        if link is None or link.worker_id != worker or "file.put" not in link.capabilities:
            return "对应电脑当前未连接或未开放文件接收。"
        try:
            upload = await asyncio.to_thread(_copy_verified_upload, service, current[2])
        except (OSError, ValueError):
            return "暂存文件已变化，请重新发送附件。"
        try:
            if Requester.from_admission(await asyncio.to_thread(runtime.authorize, message), message) != requester:
                raise PermissionError("Work authorization changed")
            room = message.conversation
            origin = Origin(room.provider.platform, room.provider.instance, room.bot, room.peer, room.thread)
            revision = await asyncio.to_thread(runtime.identities.authorization_revision)
            params = {"root": root, "filename": filename, "artifact_id": upload["artifact_id"], "overwrite": True,
                      "expected_sha256": old_digest, "target_identity": target_identity}
            receipt = await service.submit(requester, f"work-overwrite:{task}", "file.put", params, origin,
                                           policy_revision=revision, upload=upload)
        except (ConnectionError, NotImplementedError, PermissionError, ValueError):
            (service.upload_root / upload["artifact_id"]).unlink(missing_ok=True)
            raise
    return submission_receipt(service, receipt)
