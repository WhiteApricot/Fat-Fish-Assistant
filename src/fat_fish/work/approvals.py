"""Original-conversation previews and bounded Work user responses."""
import asyncio
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import re
import time

from .task_numbers import short_id
from fat_fish.communication.model import Outgoing
from fat_fish.core.identity import Role
from fat_fish.work.commands import system_text
from fat_fish.work.context import WorkAgentReply, task_reply
from fat_fish.work.presentation import approval_action_text, evidence_text
from fat_fish.work.protocol import uuid_text
from fat_fish.work.security import Requester


@dataclass(frozen=True)
class ApprovalPreview(WorkAgentReply):
    """A display whose approval may be armed only with a native receipt."""


def pending_request(row, *, clock=time.time):
    try:
        result = json.loads(row["result"] or "null")
        ident = uuid_text(result["request_id"])
        digest = result["digest"]
        prompt = result["prompt"]
        expires = result["expires_at"]
        if isinstance(expires, str):
            expiry = datetime.fromisoformat(expires.replace("Z", "+00:00"))
            if expiry.tzinfo is None:
                return None
            expires = expiry.timestamp()
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if (not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest)
            or not isinstance(prompt, str) or not 0 < len(prompt.strip()) <= 1200
            or "\x00" in prompt or type(expires) not in {int, float}
            or not 0 < expires - clock() <= 310):
        return None
    return ident, digest, prompt


async def preview_computer(runtime, pending_actions, message, admission, selectors, *, natural=False):
    from .service import Origin

    workspace, window, goal = selectors
    args = message.event_id, workspace, window, goal, Origin.quote_message_id(message), natural is True
    body = (f"DSH 将操作已登记窗口「{window}」，工作区「{workspace}」。\n"
            f"任务：{goal}\n请发送 /confirm 开始，或发送 /cancel 取消。")
    if workspace == "@official-cua":
        body = ("DSH 原生 Computer Use 将按以下要求操作桌面应用，可能读取窗口内容并交给模型处理。"
                f"\n任务：{goal}\n请发送 /confirm 开始，或发送 /cancel 取消。应用授权会另行询问。")
    return await send_preview(runtime, pending_actions, message, admission, "work-computer", args, body)


async def send_preview(runtime, pending_actions, message, admission, operation, args, body, *, attachment=None):
    room = message.conversation
    if room.provider.platform != "qq":
        return "此电脑操作需要在 QQ 私聊预览并确认。"
    actor = admission.principal_id, message.sender.storage_key
    scope = room.storage_key
    if pending_actions.peek(actor, scope) is not None:
        return "请处理当前待确认操作，再发起本机应用任务。"
    pending_actions.issue(actor, scope, operation + "-preparing", args)
    marker = pending_actions.peek(actor, scope)
    armed = False

    def current():
        actual = runtime.authorize(message)
        try:
            return (Requester.from_admission(actual, message).role == "owner"
                    and actual.principal_id == admission.principal_id
                    and pending_actions.peek(actor, scope) == marker)
        except PermissionError:
            return False

    def activate(receipt):
        nonlocal armed
        if receipt.verified and current():
            pending_actions.issue(actor, scope, operation, args)
            armed = True

    key = hashlib.sha256(f"{operation}:{message.event_id}".encode()).hexdigest()
    try:
        if attachment is not None:
            attachment_key = hashlib.sha256(f"{key}:attachment".encode()).hexdigest()
            sent = await runtime.send(message.sender, room, Outgoing("", (attachment,)), attachment_key,
                                      proactive=True, recheck=current)
            if not sent:
                return "补丁文件未收到平台回执，电脑任务尚未提交。"
        await runtime.send(message.sender, room, ApprovalPreview(system_text(body)), key,
                           proactive=True, recheck=current, after_submit=activate)
    except (OSError, ValueError, LookupError):
        return "无法确认操作预览已发送，电脑任务尚未提交。"
    finally:
        if pending_actions.peek(actor, scope) == marker:
            pending_actions.consume_latest(actor, scope)
    if not armed:
        return "操作预览未收到平台回执，电脑任务尚未提交。"


async def decide_computer(service, runtime, message, admission, pending, *, approved):
    if not approved:
        return "已取消本机应用任务。"
    source, workspace, window, goal, *native_source = pending
    return await submit_computer(service, runtime, message, admission, source, (workspace, window, goal),
                                 native_source[0] if native_source else None,
                                 natural=len(native_source) > 1 and native_source[1] is True)


async def submit_computer(service, runtime, message, admission, source, selectors, native_source, *, full=False, natural=False):
    from .commands import submission_receipt
    from .service import Origin

    actual = await asyncio.to_thread(runtime.authorize, message)
    requester = Requester.from_admission(actual, message)
    if service is None or requester.role != "owner" or actual.principal_id != admission.principal_id:
        raise PermissionError("Work permission denied")
    workspace, window, goal = selectors
    room = message.conversation
    origin = Origin(room.provider.platform, room.provider.instance, room.bot, room.peer, room.thread,
                    native_message_id=native_source, natural=natural)
    revision = await asyncio.to_thread(runtime.identities.authorization_revision)
    parameters = {"engine": "dsh", "mode": "app" if workspace == "@official-cua" else "background",
                  "workspace_id": workspace,
                  "window_alias": window, "goal": goal, "computer_use": True}
    if full:
        parameters["approval_mode"] = "full"
    try:
        row = await service.submit(requester, source, "agent.run", parameters, origin, policy_revision=revision)
    except (ConnectionError, NotImplementedError):
        return "电脑当前未连接或未开放 DSH 任务能力。"
    return submission_receipt(service, row)


PROJECT_OPTIONS = {"记住": "remember_project", "登记脚本": "register_script"}


def project_answer(text):
    parts = text.split()
    if len(parts) == 2 and parts[0] == "同意" and parts[1] in PROJECT_OPTIONS:
        return parts[1]
    return None


def project_preferences(row):
    if row["action"] != "project.lookup":
        return {}
    choices = json.loads(row["result"]).get("choices", [])
    return {label: key for label, key in PROJECT_OPTIONS.items()
            if key in choices}


async def preview(service, runtime, pending_actions, row):
    from .delivery import resolve

    if row["role"] != "owner":
        return
    request = pending_request(row)
    actor, room = await asyncio.to_thread(resolve, runtime, row)
    if request is None:
        from .delivery import DeliveryDeferred, send_part

        def still_waiting():
            saved = service.store.get(row["id"])
            resolve(runtime, row)
            return saved is not None and saved["seq"] == row["seq"] and saved["state"] == row["state"]

        task = short_id(row["id"])
        text = system_text(f"电脑任务 {task} 的请求已过期或不完整，无法作答。请用 /work show {task} 核对状态。")
        try:
            await send_part(runtime, actor, room, task_reply(row, actor, room, text),
                            preview_operation(row["id"], f"invalid:{row['seq']}"), recheck=still_waiting)
        except DeliveryDeferred as exc:
            return exc.issue if still_waiting() else None
        return
    ident, digest, prompt = request
    args = row["id"], ident, digest
    pending_actor = row["principal"], row["account"]
    scope = row["conversation"]
    approval = row["state"] == "waiting_approval"
    if approval and room.provider.platform not in {"qq", "lark"}:
        return

    def current():
        try:
            saved = service.store.get(row["id"])
            resolve(runtime, row)
        except (PermissionError, ValueError):
            return False
        return saved is not None and saved["seq"] == row["seq"] and pending_request(saved) == request

    def activate(receipt):
        if receipt.verified and current() and pending_actions.peek(pending_actor, scope) is None:
            pending_actions.issue(pending_actor, scope, "work-approval", args)

    body = f"电脑任务 {short_id(row['id'])}\n{evidence_text(prompt, limit=1200)}\n"
    if approval:
        action = json.loads(row["result"]).get("action")
        if detail := approval_action_text(action):
            body += detail + "\n"
        body += "请引用这条消息回复「同意」或「拒绝」。只有一项待审批时，也可发送 /confirm 或 /cancel。"
        for label in project_preferences(row):
            body += f"\n回复「同意 {label}」可同时{label}。"
    else:
        body += f"请引用这条消息直接回答，或使用 /work answer {short_id(row['id'])} [回答]。"
    reply = task_reply(row, actor, room, system_text(body), kind=ApprovalPreview if approval else WorkAgentReply)
    operation = preview_operation(row["id"], ident)
    from .delivery import DeliveryDeferred, send_part

    try:
        await send_part(runtime, actor, room, reply, operation,
                        recheck=current, after_submit=activate if approval else None)
    except DeliveryDeferred as exc:
        return exc.issue if current() else None


def preview_operation(task_id, request_id):
    return hashlib.sha256(f"work-preview:{task_id}:{request_id}".encode()).hexdigest()


def _unbound_choice(service, requester, text):
    """Recognize only options from live Worker questions, never grant a decision."""
    answer = text.strip()
    waiting = getattr(getattr(service, "store", None), "waiting_for", None)
    if not waiting or not answer or len(answer) > 1200 or answer.startswith("/"):
        return None
    matches = []
    for row in waiting(requester):
        if row["state"] != "waiting_input" or not (request := pending_request(row)):
            continue
        # Existing Worker versions render numbered options in the question itself.
        options = re.findall(r"^([1-9][0-9]*)[.] +([^\r\n]+)", request[2], re.MULTILINE)
        if not options:
            choices = json.loads(row["result"]).get("choices")
            if isinstance(choices, list) and all(isinstance(item, str) and item.strip() for item in choices):
                options = [(str(i), label) for i, label in enumerate(choices, 1)]
        if any(answer == number or answer == label.strip() for number, label in options):
            matches.append(short_id(row["id"]))
    if len(matches) > 1:
        return "多项电脑任务都包含这个选项，尚未转交。请引用对应提问回答，或发送 /work answer 任务号 回答。"
    if matches:
        return (f"这条选择没有绑定电脑任务，尚未转交。请引用任务 {matches[0]} 的提问回答，"
                f"或发送 /work answer {matches[0]} 选项序号。")
    return None


async def respond(service, runtime, pending_actions, message, admission, *, approval=None, before_control=None):
    """Route a native reply through the verified receipt for the exact active request."""
    option = project_answer(message.text) if approval is None else None
    room = message.conversation
    if (service is None or admission.role != Role.OWNER or room.kind.value != "private"
            or room.provider.platform not in {"qq", "lark"} or message.media):
        return None
    requester = Requester.from_admission(admission, message)
    if message.reply_to is None and approval is None and not option:
        return await asyncio.to_thread(_unbound_choice, service, requester, message.text)

    def select():
        candidates = []
        for row in service.store.waiting_for(requester):
            request = pending_request(row)
            if request is None or (message.reply_to is None and row["state"] != "waiting_approval"):
                continue
            receipt = runtime.outbound_receipt_id(room, preview_operation(row["id"], request[0]))
            if message.reply_to is None or receipt == message.reply_to:
                candidates.append((row, request, receipt))
        stale = False
        if not candidates and message.reply_to:
            stale = any(
                runtime.outbound_receipt_id(room, preview_operation(task, request)) == message.reply_to
                for task, request in service.store.recent_requests(requester)
            )
        return candidates, stale

    candidates, stale = await asyncio.to_thread(select)
    if not candidates:
        if stale:
            return "这项电脑任务已不再等待这条回复。"
        if option:
            return "没有匹配的待审批项目，请引用最新的项目审批提示。"
        return None
    if len(candidates) != 1:
        return "有多项电脑任务等待确认，请引用要处理的那条提示。"
    row, request, receipt = candidates[0]
    if receipt is None:
        return "电脑任务的审批提示尚未送达，请等提示出现再确认。"
    actual = await asyncio.to_thread(runtime.authorize, message)
    try:
        current = Requester.from_admission(actual, message)
    except PermissionError:
        current = None
    if current != requester:
        return "当前会话权限不足。"
    if row["state"] == "waiting_approval":
        preference = None
        if approval is None:
            answer = message.text.strip().casefold()
            if option:
                preference = project_preferences(row).get(option)
            if preference or answer in {"同意", "确认", "批准", "允许", "yes", "approve"}:
                approval = True
            elif answer in {"拒绝", "不同意", "取消", "否", "no", "deny", "reject"}:
                approval = False
            else:
                return "请引用该审批提示并回复「同意」或「拒绝」。"
        args = (row["id"], request[0], request[1])
        pending_actor = requester.principal, requester.account
        pending = pending_actions.peek(pending_actor, requester.conversation)
        if pending is not None and pending[1:3] == ("work-approval", args):
            pending_actions.consume_latest(pending_actor, requester.conversation)
        if before_control:
            await before_control()
        return await decide(service, message, actual, args, approved=approval, preference=preference)
    if approval is not None:
        return "这是电脑任务待回答的问题，请引用提示并输入回答。"
    answer = message.text.strip()
    if not answer or len(answer) > 2000 or "\x00" in answer:
        return "请回复一段不超过 2000 字的有效文字。"
    try:
        if before_control:
            await before_control()
        await service.control(requester, row["id"], "task.answer", request_id=request[0], answer=answer)
    except ValueError:
        return "电脑任务的问题已变化或过期。"
    except ConnectionError:
        return "电脑当前未连接，回答尚未转交。"
    return "已转交回答，请以电脑任务回执为准。"


async def decide(service, message, admission, pending, *, approved, preference=None):
    requester = Requester.from_admission(admission, message)
    if service is None or requester.role != "owner":
        raise PermissionError("Work permission denied")
    task_id, request_id, digest = pending
    row = await service.owned(requester, task_id)
    request = pending_request(row)
    if row["state"] != "waiting_approval" or not request or request[:2] != (request_id, digest):
        return "电脑任务的确认请求已变化或过期。"
    try:
        await service.control(requester, task_id, "task.approval", request_id=request_id,
                              digest=digest, approved=approved, **({"preference": preference} if preference else {}))
    except ValueError:
        return "电脑任务的确认请求已变化或过期。"
    except ConnectionError:
        return "电脑当前未连接，操作未继续。"
    return "已转交批准，等待电脑回执。" if approved else "已转交拒绝。"
