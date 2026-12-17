"""Resolve persisted Work result delivery through the existing FFA communication scope."""
import asyncio
from dataclasses import replace
import hashlib
import json
import logging
from pathlib import Path
import time

from .task_numbers import short_id
from fat_fish.commands.usage_mode import read_mode
from fat_fish.communication.model import DeliveryRejected, NotSubmitted
from fat_fish.communication.model import Account, ChatKind, Conversation, Media, Outgoing, ProviderId, identifier
from fat_fish.persona.persona_reply import daily_reply_segments, reply_segments

from .artifacts import ARTIFACT_RETENTION_SECONDS
from .commands import describe, system_text
from .context import WorkFileReply, WorkGroupPopup, WorkGroupScreenshot, public_agent_artifact, task_reply, artifact_evidence, artifact_excerpt, inline_agent_report
from .effects import interactive_popup, popup_selection
from .presentation import agent_receipt_text, edit_summary_text, evidence_text, failure_text
from .security import TRUSTED_GROUP, Requester, authorize, authorize_artifact_retry, verify_group_member

IN_PROGRESS = {"pending_submit", "submitted", "queued", "running", "paused"}
CANCEL_IN_PROGRESS = IN_PROGRESS | {"cancelling", "waiting_input", "waiting_approval"}
ACCEPTED_DELIVERY = {"submitted", "delivered"}
PREVIOUS_DELIVERY = ACCEPTED_DELIVERY | {"processing", "uncertain", "unknown"}
logger = logging.getLogger(__name__)


def resolve(runtime, row):
    origin = json.loads(row["origin"])
    provider = ProviderId(origin["platform"], origin["instance"])
    kind = ChatKind(origin.get("kind", "private"))
    room = Conversation(provider, origin["bot"], kind, origin["peer"], origin["thread"])
    actor = Account(provider, origin["sender"] if kind is ChatKind.GROUP else room.peer)
    admission = runtime.permissions.conversation(actor, room)
    actual = Requester.from_conversation(admission, actor, room)
    if any(row[key] != getattr(actual, key) for key in ("principal", "account", "conversation", "role")):
        raise PermissionError("Work actor changed")
    if actual.role == TRUSTED_GROUP and origin.get("trust_revision") != actual.trust_revision:
        raise PermissionError("Work group trust changed")
    authorize(actual, row["action"], json.loads(row["params"]))
    return actor, room


class DeliveryDeferred(Exception):
    def __init__(self, issue):
        self.issue = issue


async def send_part(runtime, actor, room, reply, operation, **options):
    try:
        sent = await runtime.send(actor, room, reply, operation, proactive=True, **options)
    except (NotSubmitted, DeliveryRejected):
        sent = False
    if sent or not hasattr(runtime, "outbound_state"):
        return sent
    state = await asyncio.to_thread(runtime.outbound_state, room, operation)
    if state in ACCEPTED_DELIVERY:
        return True
    if state in PREVIOUS_DELIVERY:
        raise DeliveryDeferred("uncertain")
    raise DeliveryDeferred("failed" if state == "rejected" else "retry")


async def deliver(service, runtime, task_id, *, retry=False, request_id=None, render_agent=None, render_screen=None):
    if retry:
        identifier(request_id)
    async with service.task_lock(task_id):
        try:
            return await _deliver(service, runtime, task_id, retry=retry, request_id=request_id, render_agent=render_agent, render_screen=render_screen)
        except DeliveryDeferred as exc:
            return "暂时无法确认附件已送达，请稍后查看任务状态。" if retry else exc.issue


async def _daily_agent(runtime, row):
    return (row["action"] == "agent.run" and json.loads(row["origin"]).get("natural") is True
            and await asyncio.to_thread(read_mode, getattr(runtime, "mode_directory", None)) == "daily")


async def deliver_progress(service, runtime, task_id, *, cancelling=False, notes_for=None, voice=None):
    from fat_fish.commands.progress import voice_now, waiting_messages

    states = CANCEL_IN_PROGRESS if cancelling else IN_PROGRESS

    def pending(row):
        return (row is not None and row["state"] in states
                and (task_id in service.cancel_requests) == cancelling
                and (cancelling or row["action"] != "effect.play" or not interactive_popup(json.loads(row["params"]))
                     or not service.store.popup_started(task_id)))

    async with service.task_lock(task_id):
        row = await asyncio.to_thread(service.store.get, task_id)
        if not pending(row):
            return
        actor, room = await asyncio.to_thread(resolve, runtime, row)
        if row["role"] == TRUSTED_GROUP:
            await verify_group_member(runtime, actor, room)

        def recheck():
            current = service.store.get(task_id)
            if not pending(current):
                return False
            try:
                resolve(runtime, current)
            except PermissionError:
                return False
            return True

        key = "work-cancel-progress" if cancelling else "work-progress"
        operation = hashlib.sha256(f"{key}:{task_id}".encode()).hexdigest()
        status = "正在取消，等待电脑确认停止。" if cancelling else "仍在处理中，完成后会发送结果。"
        text = system_text(f"电脑任务 {short_id(task_id)} {status}")
        developer = await asyncio.to_thread(read_mode, getattr(runtime, "mode_directory", None)) == "developer"
        notes = ""
        if notes_for:
            try:
                notes = await asyncio.to_thread(notes_for, row, room)
            except (OSError, ValueError, LookupError, sqlite3.Error):
                logger.info("Work progress persona notes unavailable")
        persona = voice_now(voice, notes, "cancel" if cancelling else "work")
        for index, line in enumerate(waiting_messages(developer, text, persona)):
            if not await asyncio.to_thread(recheck):
                break
            key_id = operation if not index else hashlib.sha256(f"{key}:persona:{task_id}".encode()).hexdigest()
            await runtime.send(actor, room, Outgoing(line), key_id, proactive=True, recheck=recheck)


def _edit_patch_notice(task_id, result, params, has_patch):
    if not has_patch:
        return ""
    applied = result.get("applied") is True
    apply_error = result.get("apply_error")
    prefix = ""
    if not applied and isinstance(apply_error, str) and apply_error:
        reason = failure_text("workspace.apply", "failed", apply_error)
        prefix = f"已生成补丁，未能应用。{reason}。\n"
    if applied:
        return f"已应用到工作区「{params['workspace_id']}」。可用 /work fetch {short_id(task_id)} 查看补丁。"
    return prefix + f"可用 /work fetch {short_id(task_id)} 查看补丁，或用 /work apply {short_id(task_id)} 预览并申请应用。"


async def _deliver(service, runtime, task_id, *, retry, request_id=None, render_agent=None, render_screen=None):
    row = await asyncio.to_thread(service.store.get, task_id)
    if not row:
        return
    if not retry and row["state"] in IN_PROGRESS | {"waiting_input", "waiting_approval", "cancelling"}:
        if row["action"] != "effect.play" or row["state"] != "running":
            return
    if retry:
        authorize_artifact_retry(row)
    actor, room = await asyncio.to_thread(resolve, runtime, row)
    group = row["role"] == TRUSTED_GROUP
    if group:
        await verify_group_member(runtime, actor, room)
    result = json.loads(row["result"] or "null")
    agent = row["action"] == "agent.run"
    screenshot = row["action"] == "screen.capture"
    deferred_screen = screenshot and task_id in getattr(service, "deferred_screens", ())
    if deferred_screen:
        service.deferred_screens.discard(task_id)
    script_failure = (row["state"] == "failed" and
                      (row["action"] == "script.run" or row["action"] == "project.lookup" and row["code"] == "script_failed"))
    edit_params = json.loads(row["params"]) if agent else {}
    edit_task = edit_params.get("edit_workspace") is True
    has_patch = edit_task and isinstance(result, dict) and isinstance(result.get("patch"), dict)
    primary = result.get("artifact") if isinstance(result, dict) else None
    artifact = public_agent_artifact(result) if agent and not retry else primary
    media = ()
    file_scope = ""
    excerpt = ""
    artifact_id = artifact.get("artifact_id") if isinstance(artifact, dict) else None
    stored = None
    missing = None
    if isinstance(artifact_id, str):
        stored = await asyncio.to_thread(service.store.artifact, task_id, artifact_id, include_expired=True,
                                         valid_after=time.time() - ARTIFACT_RETENTION_SECONDS)
        if not stored:
            missing = "任务产物还未送到肥鱼助手，请稍后重试。"
        elif stored.get("expired"):
            missing = "任务产物已过保留期限，请重新发起取件。"
        elif not await asyncio.to_thread(Path(stored["path"]).is_file):
            missing = "任务产物已无法读取，请重新发起取件。"
        else:
            missing = None
        if missing:
            if retry:
                return missing
            if not stored and not (agent or script_failure):
                # The result and its attachment can arrive in different frames.
                pending = await asyncio.to_thread(service.store.pending_delivery, task_id)
                if pending and pending["attempts"] < 3:
                    return "retry"
            stored = None
    if stored is not None:
        if retry and edit_task and (has_patch or stored["filename"].lower().endswith((".patch", ".diff"))):
            from .patches import verified_patch

            verified = await asyncio.to_thread(verified_patch, service, row)
            if verified is None:
                return "这份补丁未通过校验，无法发送。"
        if screenshot and stored["content_type"] not in {"image/png", "image/jpeg"}:
            missing = "截图格式不受支持，无法发送。"
            if retry:
                return missing
            stored = None
    if stored is not None:
        kind = "image" if screenshot else "file"
        if kind == "file" and row["role"] != "owner":
            return
        media = (Media(kind, stored["path"], stored["content_type"], stored["filename"]),)
        if kind == "file":
            info = await asyncio.to_thread(artifact_evidence, result, stored)
            excerpt = info["file_excerpt"] if info else await asyncio.to_thread(artifact_excerpt, result, stored)
            file_scope = info.get("file_scope", "")
    if retry and not media:
        return "这项任务没有可重新发送的产物。"

    def scope_live():
        try:
            resolve(runtime, row)
        except PermissionError:
            return False
        return True

    def recheck():
        if not scope_live():
            return False
        return stored is None or service.store.artifact(
            task_id, artifact_id, valid_after=time.time() - ARTIFACT_RETENTION_SECONDS
        ) == stored

    async def send(reply, operation_key, *, check=recheck):
        operation = hashlib.sha256(operation_key.encode()).hexdigest()
        return await send_part(runtime, actor, room, reply, operation, recheck=check)

    def outbound_state(operation_key):
        return runtime.outbound_state(room, hashlib.sha256(operation_key.encode()).hexdigest())

    if not retry and row["action"] == "effect.play":
        params = json.loads(row["params"])
        if interactive_popup(params):
            if not group and (room.kind is not ChatKind.PRIVATE or room.provider.platform not in {"qq", "lark"}):
                return
            started = await asyncio.to_thread(service.store.popup_started, task_id)
            quote = json.loads(row["origin"]).get("native_message_id") if group else None
            def popup_reply(text):
                if group:
                    return WorkGroupPopup(system_text(text), reply_to=quote, actor=actor)
                return Outgoing(system_text(text))

            if started:
                await send(popup_reply("电脑已开始显示弹窗。"),
                           f"work-popup-started:{task_id}", check=scope_live)
            if row["state"] == "running":
                return
            if row["state"] == "succeeded" and isinstance(result, dict):
                selected = popup_selection(params, result)
                if started and selected:
                    if group:
                        await verify_group_member(runtime, actor, room)
                    await send(popup_reply(f"弹窗已选择「{selected}」。"),
                               f"work-popup-selection:{task_id}", check=scope_live)
                return

    receipt_id = f"{task_id}:{row['seq']}"
    if row["state"] == "outcome_unknown":
        receipt_id += ":unknown"
    previous_key = f"work:{receipt_id}:{bool(media)}"
    if retry:
        reply = (Outgoing("", media) if screenshot else
                 WorkFileReply("" if agent or script_failure else system_text(describe(row, details=True)),
                               media, excerpt=excerpt, file_scope=file_scope))
        await send(reply, f"work-fetch:{task_id}:{request_id}")
        return True

    text = system_text(describe(row, details=True))
    if missing and not (agent or script_failure):
        await send(Outgoing(system_text(f"{describe(row)}\n{missing}")),
                   f"work-screen-text:{receipt_id}" if screenshot else previous_key, check=scope_live)
        return
    if script_failure:
        # Private file uploads omit the caption. Keep both existing delivery keys across upgrades.
        await send(Outgoing(text), f"work:{receipt_id}:False", check=scope_live)
        if media:
            await send(WorkFileReply("", media, excerpt=excerpt, file_scope=file_scope), previous_key)
        return
    if screenshot and media:
        if await asyncio.to_thread(outbound_state, previous_key) in PREVIOUS_DELIVERY:
            return
        text_key = f"work-screen-text:{receipt_id}"
        sent = await send(Outgoing(text), text_key)
        if sent or await asyncio.to_thread(outbound_state, text_key) in ACCEPTED_DELIVERY:
            image = WorkGroupScreenshot("", media, actor=actor) if group else Outgoing("", media)
            image_key = f"work-screen-image:{receipt_id}"
            sent_image = await send(image, image_key)
            if (render_screen and row["role"] == "owner" and json.loads(row["params"]).get("describe")
                    and (deferred_screen or not json.loads(row["origin"]).get("natural")) and await asyncio.to_thread(recheck)
                    and (sent_image or await asyncio.to_thread(outbound_state, image_key) in ACCEPTED_DELIVERY)
                    and not await asyncio.to_thread(outbound_state, f"work-image-voice:{receipt_id}:0")):
                from .screens import image_content
                content = await asyncio.to_thread(image_content, service, task_id, artifact)
                if content and await asyncio.to_thread(recheck):
                    voice = await render_screen(room, row["principal"], content)
                    for index, part in enumerate(daily_reply_segments(voice or "截图发过去了，这次没看清内容")):
                        await send(Outgoing(part), f"work-image-voice:{receipt_id}:{index}")
        return
    if agent:
        if not edit_task:
            old_media_key = f"work:{receipt_id}:{isinstance(primary, dict) and isinstance(primary.get('artifact_id'), str)}"
            if await asyncio.to_thread(outbound_state, old_media_key) in PREVIOUS_DELIVERY:
                return
        text_key = (f"work-edit-summary:{receipt_id}" if edit_task and row["state"] == "succeeded"
                    else f"work-agent-text:{receipt_id}")
        status = text if row["state"] != "succeeded" else system_text(describe(row))
        if notice := _edit_patch_notice(task_id, result, edit_params, has_patch):
            status = system_text(f"{status}\n{notice}")
        summary_key = f"work-agent-persona:{receipt_id}"
        origin = json.loads(row["origin"])
        natural = origin.get("natural")
        requested_segments = origin.get("summary_segments")
        if not natural or type(requested_segments) is not int or not 1 <= requested_segments <= 5:
            requested_segments = None
        # Freeze which reply carries the quote before sending. A later attachment or
        # mode change must not add a second status or regenerate an earlier reply.
        parts = await asyncio.to_thread(service.store.persona_parts, task_id, row["seq"]) if natural else None
        if parts is None and natural and await _daily_agent(runtime, row):
            primary_parts = []
            preserve_notice = edit_task or edit_params.get("computer_use")
            if (row["state"] in {"succeeded", "failed"}
                    and await asyncio.to_thread(outbound_state, text_key) not in PREVIOUS_DELIVERY):
                summary = await _agent_summary(row, result, edit_params, render_agent, room,
                                               requested_segments, scope_live, persona_only=True)
                if summary:
                    primary_parts = reply_segments(summary) if requested_segments else daily_reply_segments(summary)
            frozen = {"primary": primary_parts}
            if preserve_notice and primary_parts:
                frozen = {"primary": [], "after_notice": primary_parts}
            parts = await asyncio.to_thread(service.store.persona_parts, task_id, row["seq"], frozen)
        if isinstance(parts, dict):
            primary_parts = parts["primary"]
            first = primary_parts[0] if primary_parts else text
            if notice:
                first = system_text(f"{first}\n{notice}")
        else:
            first = status
        sent = await send(task_reply(row, actor, room, first), text_key, check=scope_live)
        if not sent and await asyncio.to_thread(outbound_state, text_key) not in ACCEPTED_DELIVERY:
            return
        if isinstance(parts, dict):
            followups = parts.get("after_notice", primary_parts[1:])
            for index, part in enumerate(followups, start=1 if "after_notice" in parts else 2):
                followup = replace(task_reply(row, actor, room, part), reply_to=None)
                await send(followup, f"{summary_key}:{index}", check=scope_live)
        elif natural is not False and await asyncio.to_thread(outbound_state, summary_key) not in PREVIOUS_DELIVERY:
            if parts is None:
                summary = await _agent_summary(row, result, edit_params, render_agent,
                                               room, requested_segments, scope_live)
                if natural:
                    parts = await asyncio.to_thread(service.store.persona_parts, task_id, row["seq"],
                                                    reply_segments(summary))
                else:
                    await send(Outgoing(summary), summary_key, check=scope_live)
            if natural:
                for index, part in enumerate(parts, start=1):
                    await send(Outgoing(part), f"{summary_key}:{index}", check=scope_live)
        if media:
            inline = await asyncio.to_thread(inline_agent_report, artifact, stored)
            report = (replace(task_reply(row, actor, room, system_text(inline)), reply_to=None)
                      if inline else WorkFileReply("", media, excerpt=excerpt, file_scope=file_scope))
            await send(report, f"work-agent-report:{receipt_id}")
        return
    if (row["action"] == "project.lookup" and row["state"] == "succeeded" and not media
            and isinstance(result, dict) and isinstance(result.get("items"), list)):
        # Keep the native message ID so a later request can refer to this exact list.
        await send(replace(task_reply(row, actor, room, text), reply_to=None), previous_key)
        return
    await send(WorkFileReply(text, media, excerpt=excerpt, file_scope=file_scope), previous_key)


async def _agent_summary(row, result, edit_params, render_agent, room, requested_segments, scope_live, *, persona_only=False):
    edit_task = edit_params.get("edit_workspace") is True
    if row["state"] == "succeeded" and isinstance(result, dict):
        details = (edit_summary_text(result, limit=1500) if edit_task
                   else evidence_text(result.get("summary") or result.get("text"), limit=1500))
        details = agent_receipt_text(details, result)
        if persona_only and not details:
            return None
        summary = "结果摘要：" + details if details else "这项任务没有返回可供概括的结果。"
    else:
        summary = (describe(row, details=True).partition("\n")[2]
                   or "这项任务没有返回可供概括的结果。")
    if render_agent is not None and scope_live():
        try:
            options = {"segments": requested_segments} if requested_segments is not None else {}
            async with asyncio.timeout(10):
                rendered = await render_agent(room, row["principal"], summary, **options)
            if isinstance(rendered, str) and "【系统】" not in rendered:
                rendered = agent_receipt_text(rendered, result)
                safe = (edit_summary_text({"summary": rendered}, limit=600) if edit_task
                        else evidence_text(rendered, limit=600))
                if (safe and safe != describe(row) and
                        (requested_segments is None or len(reply_segments(safe)) == requested_segments
                         or len(reply_segments(summary)) != requested_segments)):
                    return safe
        except Exception as exc:
            logger.info("Work persona summary unavailable (%s)", type(exc).__name__)
    if persona_only:
        return None
    if row["state"] == "succeeded":
        return summary
    if row["state"] == "cancelled":
        return "我已停止跟进这项任务。"
    if row["state"] == "outcome_unknown":
        return "我还不能确定电脑上的执行结果，请先核对原任务，避免重复操作。"
    return f"这次没能完成，可以用 /work show {short_id(row['id'])} 核对详情。"
