"""Handle quoted Worker questions, session continuations and deliberate retries before ordinary chat."""
import asyncio

from fat_fish.persona.chat_settings import feature_enabled
from fat_fish.persona.persona_settings import effective_notes
from fat_fish.persona.persona_reply import management_reply
from .chat_turn import Superseded


async def quoted_work_turn(self, runtime, event, message, admission, turn, allowed, checked_send):
    from fat_fish.work.approvals import respond

    async def mark_work_response():
        token = event.get_extra("_ffa_inbox_token")
        if token is not None:
            await asyncio.to_thread(self._onebot_inbox.mark_mutation, *token)
            event.set_extra("_ffa_mutating_tool_started", True)

    reply = await respond(self._work_service, runtime, self.pending, message, admission,
                          before_control=mark_work_response)
    if reply:
        event.set_extra("_ffa_reply_is_command", True)
        event.stop_event()
        await self._send_command_receipt(event, None, reply)
        return True
    if not message.reply_to:
        return False
    from fat_fish.work.commands import DeferredWorkReceipt, WorkClarification
    from fat_fish.communication.model import ChatKind
    from fat_fish.core.identity import Role
    from fat_fish.work.project_intent import quoted_project_list
    from fat_fish.work.retry import route_quoted
    from fat_fish.work.security import Requester

    # Route verified lists before interpreting any numbers as App task references.
    if (message.conversation.kind is ChatKind.PRIVATE and message.reply_to and not message.media
            and admission.role == Role.OWNER
            and getattr(getattr(self._work_service, "store", None), "list_for", None)):
        requester = Requester.from_admission(admission, message)
        if await asyncio.to_thread(quoted_project_list, self._work_service, runtime, requester, message):
            event.set_extra("_ffa_quoted_file_list", True)
            return False

    async def before_submit():
        if turn is not None:
            await turn.ready()
            if not turn.commit():
                raise Superseded("Work turn changed before submission")
        await mark_work_response()

    def enabled():
        return feature_enabled(self.chat_settings.read(), "naturalcommand", admission.principal_id)

    result = await route_quoted(self._work_service, runtime, message, admission, allowed=allowed,
                                before_submit=before_submit, enabled=enabled, context=self.context,
                                origin=getattr(event, "unified_msg_origin", None))
    if result is not None:
        event.set_extra("_ffa_reply_is_command", True)
        event.stop_event()
        if isinstance(result, DeferredWorkReceipt):
            return True
        from fat_fish.commands.usage_mode import read_mode
        daily = await asyncio.to_thread(read_mode, self.path.parent) == "daily"
        if isinstance(result, WorkClarification):
            # A quote mismatch is a routing decision, not a missing detail for the model to infer.
            if await asyncio.to_thread(allowed):
                if daily:
                    await checked_send(event.plain_result(str(result)))
                else:
                    await self._send_command_receipt(event, None, result)
            return True
        if daily:
            event.set_extra("_ffa_daily_natural", True)
        elif await self._send_command_receipt(event, None, result, management=True) != "submitted":
            return True
        if await asyncio.to_thread(allowed):
            notes = effective_notes(await asyncio.to_thread(self.chat_settings.read), admission.principal_id, "")
            voice = await self._render_natural_feedback(event, message.conversation, result, notes)
            if await asyncio.to_thread(allowed):
                await checked_send(event.plain_result(management_reply(
                    voice, notes=notes, previous_notes=notes,
                    fallback=result if daily else "这次没能继续电脑任务。",
                )))
        return True
    return False
