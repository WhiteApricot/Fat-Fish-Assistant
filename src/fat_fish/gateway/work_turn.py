"""Handle quoted Worker questions and deliberate retries before ordinary chat."""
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
    from fat_fish.work.commands import DeferredWorkReceipt
    from fat_fish.work.retry import retry_failure

    async def before_retry():
        if turn is not None:
            await turn.ready()
            if not turn.commit():
                raise Superseded("Work retry turn changed before submission")
        await mark_work_response()

    retry = await retry_failure(
        self._work_service, runtime, message, admission, allowed=allowed, before_submit=before_retry,
        enabled=lambda: feature_enabled(self.chat_settings.read(), "naturalcommand", admission.principal_id),
    )
    if retry is not None:
        event.set_extra("_ffa_reply_is_command", True)
        event.stop_event()
        if not isinstance(retry, DeferredWorkReceipt):
            delivery = await self._send_command_receipt(event, None, retry, management=True)
            if delivery == "submitted" and await asyncio.to_thread(allowed):
                notes = effective_notes(await asyncio.to_thread(self.chat_settings.read), admission.principal_id, "")
                voice = await self._render_natural_feedback(event, message.conversation, retry, notes)
                persona_result = event.plain_result(management_reply(
                    voice, notes=notes, previous_notes=notes, fallback="这次没能重试电脑任务。",
                ))
                await checked_send(persona_result)
        return True
    return False
