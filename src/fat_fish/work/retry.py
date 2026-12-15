"""Route explicit continuations and safe retries from their original private chat."""
import asyncio
from dataclasses import replace
import hashlib
import json
import re

from .task_numbers import short_id
from fat_fish.communication.model import ChatKind
from fat_fish.core.identity import Role

from .commands import DeferredWorkReceipt, WorkClarification, agent_parameters
from .session_router import choose_session, SessionChoiceError
from .security import Requester
from .service import Origin


_RETRY = re.compile(r"(?:请\s*)?(?:再试(?:一次|一下)|重试(?:一次|一下)?)\s*[。！!]*")


def explicit_retry(text):
    return _RETRY.fullmatch(text.strip()) is not None


def _quoted_failure(runtime, room, parent_id, rows):
    for row in rows:
        if row["state"] != "failed" or row["code"] != "native_session_in_use":
            continue
        status = hashlib.sha256(f"work-agent-text:{row['id']}:{row['seq']}".encode()).hexdigest()
        if runtime.outbound_receipt_id(room, status) == parent_id:
            return row


async def retry_failure(service, runtime, message, admission, *, enabled, allowed, before_submit):
    room = message.conversation
    if (service is None or admission.role != Role.OWNER or room.kind is not ChatKind.PRIVATE
            or room.provider.platform not in {"qq", "lark"} or not message.reply_to or message.media
            or not explicit_retry(message.text)):
        return None
    requester = Requester.from_admission(admission, message)
    rows = await asyncio.to_thread(service.store.session_history, requester)
    failure = await asyncio.to_thread(_quoted_failure, runtime, room, message.reply_to, rows)
    if failure is None:
        return None
    if not await asyncio.to_thread(allowed):
        return "当前会话权限已变化，未重试。"
    if not await asyncio.to_thread(enabled):
        return "当前会话的自然语言指令已关闭，未重试。"
    try:
        old = await service.owned(requester, failure["id"])
    except (PermissionError, ValueError):
        return "无法核对这条失败回执对应的任务，未重试。"
    if old["state"] != "failed" or old["code"] != "native_session_in_use":
        return "这次失败的状态已经变化，请查看最新任务。"
    params, original = json.loads(old["params"]), json.loads(old["origin"])
    if (params.get("engine") != "codex" or params.get("mode") != "app"
            or params.get("computer_use") or params.get("edit_workspace")
            or not params.get("resume_task_id") or not original.get("native_message_id")):
        return "只能直接重试因会话占用而未开始的只读 Codex 接续任务。请重新确认原操作。"
    try:
        previous = await service.owned(requester, params["resume_task_id"])
    except (PermissionError, ValueError):
        return "无法核对原会话所属任务，未重试。"
    prior = json.loads(previous["params"])
    if (previous["action"] != "agent.run" or previous["worker_id"] != old["worker_id"]
            or previous["state"] != "succeeded" or json.loads(previous["result"] or "{}").get("can_continue") is not True
            or any(prior.get(key) != params.get(key) for key in ("engine", "workspace_id", "mode", "edit_workspace"))):
        return "原会话记录已变化，请核对任务后再接续。"
    source = f"work-retry:{old['id']}"
    existing = await asyncio.to_thread(service.store.get_by_source, source)
    if existing:
        return f"这条失败回执已重试过，请查看电脑任务 {short_id(existing['id'])}。"
    if any(row["created"] > old["created"] and json.loads(row["params"]) == params for row in rows):
        return "这次操作已有较新的任务，请查看最新回执。"
    link = service.transport.link
    if link is None or link.worker_id != old["worker_id"]:
        return "发起原任务的电脑当前未连接，未重试。"
    if "agent.sessions" not in link.capabilities:
        return "当前电脑的 Worker 暂不支持接续原会话。"
    origin = replace(Origin.from_message(message, native_quote=True, natural=True),
                     native_message_id=original["native_message_id"], native_chat_id=original.get("native_chat_id"),
                     summary_segments=original.get("summary_segments"))
    await before_submit()
    revision = await asyncio.to_thread(runtime.identities.authorization_revision)
    if (not await asyncio.to_thread(allowed) or not await asyncio.to_thread(enabled)
            or service.transport.link is not link):
        return "会话权限或电脑连接已变化，未重试。"
    try:
        row = await service.submit(requester, source, "agent.run", params, origin, policy_revision=revision)
    except ConnectionError:
        return "电脑当前未连接，未重试。"
    except NotImplementedError:
        return "当前电脑暂不支持接续原会话。"
    return DeferredWorkReceipt(row["id"], "agent.run")

# A command-like opening is required. Quoting a report for discussion is ordinary chat.
_CONTINUE = re.compile(
    r"^(?:请|麻烦)?\s*(?:(?:让|用)\s*(?:Codex|DSH)\s*)?(?:继续|接续|接着)"
    r"\s*(?:这(?:个|项|条)?|该|原(?:来)?的?|上(?:个|一项))?\s*(?:任务|会话|对话)(?=$|[\s，,。！!：:；;])", re.I,
)


async def continue_quoted(service, runtime, message, admission, *, enabled, allowed, before_submit):
    room = message.conversation
    if (service is None or admission.role != Role.OWNER or room.kind is not ChatKind.PRIVATE
            or room.provider.platform not in {"qq", "lark"} or not message.reply_to or message.media
            or not _CONTINUE.match(message.text.strip())):
        return None
    if not await asyncio.to_thread(allowed) or not await asyncio.to_thread(enabled):
        return "当前会话权限已变化或自然语言指令已关闭，未接续。"
    requester = Requester.from_admission(admission, message)
    link = service.transport.link
    if link is None:
        return "发起原任务的电脑当前未连接，未接续。"
    if "agent.sessions" not in link.capabilities:
        return "当前电脑暂不支持接续原会话。"
    try:
        params = agent_parameters([message.text], natural=True)
        choice, source, reason = await choose_session(
            service, requester, message, params, original_text=message.text,
            receipt_lookup=runtime.outbound_receipt_id,
        )
        if choice != "resume":
            return "请明确要接续原会话还是新开会话。"
        prior = await service.owned(requester, source)
    except SessionChoiceError as exc:
        return WorkClarification(str(exc))
    except (PermissionError, ValueError):
        return "无法核对原任务和接续要求，未接续。"
    old = json.loads(prior["params"])
    if (prior["worker_id"] != link.worker_id or prior["state"] != "succeeded"
            or old.get("computer_use") or old.get("edit_workspace")):
        return "请引用这台电脑上的只读 App 任务成功回执。"
    origin = replace(Origin.from_message(message, native_quote=True, natural=True),
                     session_source=source, session_reason=reason)
    await before_submit()
    revision = await asyncio.to_thread(runtime.identities.authorization_revision)
    if (not await asyncio.to_thread(allowed) or not await asyncio.to_thread(enabled)
            or service.transport.link is not link):
        return "会话权限或电脑连接已变化，未接续。"
    try:
        row = await service.submit(requester, message.event_id, "agent.run", params, origin, policy_revision=revision)
    except (ConnectionError, NotImplementedError):
        return "当前电脑暂时无法接续任务，请核对连接和会话支持。"
    return DeferredWorkReceipt(row["id"], "agent.run")
