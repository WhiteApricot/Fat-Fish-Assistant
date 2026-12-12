"""Prepare and apply an exact workspace patch approved in the original private chat."""
import asyncio
import hashlib
import json
import re
from .project_intent import workspace_alias
import time

from .task_numbers import short_id
from fat_fish.communication.model import Media

from .approvals import send_preview
from .artifacts import ARTIFACT_RETENTION_SECONDS
from .protocol import uuid_text
from .security import Requester
from .service import Origin


PATCH_LIMIT = 8 * 1024 * 1024
PATCH_FIELDS = {"workspace_id", "artifact_id", "base_commit", "sha256"}


def verified_patch(service, row):
    """Return only a fully received patch attached to the exact successful edit task."""
    if row["role"] != "owner" or row["action"] != "agent.run" or row["state"] != "succeeded":
        return None
    submitted = json.loads(row["params"])
    result = json.loads(row["result"] or "null")
    engine = submitted.get("engine")
    if (engine not in {"codex", "dsh"} or submitted.get("mode") not in ("background", "app")
            or submitted.get("edit_workspace") is not True or not isinstance(result, dict)
            or result.get("engine") != engine):
        return None
    patch, attached = result.get("patch"), result.get("artifact")
    if not isinstance(patch, dict) or set(patch) != PATCH_FIELDS or not isinstance(attached, dict):
        return None
    artifact = patch["artifact_id"]
    try:
        uuid_text(artifact)
    except ValueError:
        return None
    workspace, base, digest = patch["workspace_id"], patch["base_commit"], patch["sha256"]
    if (not isinstance(workspace, str) or not workspace_alias(workspace)
            or workspace != submitted.get("workspace_id")
            or not isinstance(base, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", base)
            or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or artifact != attached.get("artifact_id") or digest != attached.get("sha256")):
        return None
    stored = service.store.artifact(row["id"], artifact, valid_after=time.time() - ARTIFACT_RETENTION_SECONDS)
    if not stored or any(stored.get(key) != attached.get(key)
                         for key in ("artifact_id", "filename", "size", "content_type", "sha256")):
        return None
    filename, size = stored["filename"], stored["size"]
    path = service.artifacts.path / f"{row['id']}.{artifact}.bin"
    if (not isinstance(filename, str) or not filename.lower().endswith((".patch", ".diff"))
            or type(size) is not int or not 0 < size <= PATCH_LIMIT or stored.get("path") != str(path)):
        return None
    try:
        with path.open("rb") as stream:
            data = stream.read(PATCH_LIMIT + 1)
    except OSError:
        return None
    if len(data) != size or hashlib.sha256(data).hexdigest() != digest or not data.startswith(b"diff --git "):
        return None
    return patch, Media("file", str(path), stored["content_type"], filename)


def already_applied(row):
    if row["action"] != "agent.run" or row["state"] != "succeeded":
        return False
    result = json.loads(row["result"] or "null")
    return isinstance(result, dict) and result.get("applied") is True


async def preview_patch(service, runtime, pending_actions, message, admission, task_id):
    requester = Requester.from_admission(admission, message)
    if requester.role != "owner":
        raise PermissionError("Work permission denied")
    async with service.task_lock(task_id):
        row = await service.owned(requester, task_id)
        if already_applied(row):
            return f"此补丁已应用。可用 /work fetch {short_id(task_id)} 查看补丁。"
        current = await asyncio.to_thread(verified_patch, service, row)
        if current is None:
            return "此任务没有可应用的已校验补丁。"
        patch, attachment = current
        args = (row["id"], row["worker_id"], patch["workspace_id"], patch["base_commit"],
                patch["sha256"], patch["artifact_id"])
        body = (f"请查看本条消息之前发送的完整补丁 {attachment.filename}。\n"
                f"目标工作区：{patch['workspace_id']}\n"
                "确认内容后发送 /confirm 应用，或发送 /cancel 取消。")
        return await send_preview(runtime, pending_actions, message, admission, "work-apply", args, body,
                                  attachment=attachment)


async def decide_patch(service, runtime, message, admission, pending, *, approved):
    from .commands import submission_receipt

    if not approved:
        return "已取消应用补丁。"
    actual = await asyncio.to_thread(runtime.authorize, message)
    requester = Requester.from_admission(actual, message)
    if service is None or requester.role != "owner" or actual.principal_id != admission.principal_id:
        raise PermissionError("Work permission denied")
    task, worker, workspace, base, digest, artifact = pending
    expected = dict(workspace_id=workspace, base_commit=base, sha256=digest, artifact_id=artifact)
    async with service.task_lock(task):
        row = await service.owned(requester, task)
        if already_applied(row):
            return "此补丁已应用。"
        current = await asyncio.to_thread(verified_patch, service, row)
        if row["worker_id"] != worker or current is None or current[0] != expected:
            return "补丁或原任务已变化，请重新发起补丁预览。"
        link = service.transport.link
        if link is None or link.worker_id != worker:
            return "生成补丁的电脑当前未连接。"
        if Requester.from_admission(await asyncio.to_thread(runtime.authorize, message), message) != requester:
            raise PermissionError("Work authorization changed")
        room = message.conversation
        origin = Origin(room.provider.platform, room.provider.instance, room.bot, room.peer, room.thread)
        revision = await asyncio.to_thread(runtime.identities.authorization_revision)
        try:
            applied = await service.submit(requester, f"work-apply:{task}:{digest}", "workspace.apply",
                                           expected, origin, policy_revision=revision)
        except (ConnectionError, NotImplementedError):
            return "生成补丁的电脑当前未连接或未开放补丁应用。"
    return submission_receipt(service, applied)
