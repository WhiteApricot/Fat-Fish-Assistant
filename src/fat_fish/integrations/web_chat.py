"""Use the active AstrBot conversation for web reply phrasing and progress."""

import asyncio
import logging

from fat_fish.commands.progress import compose, discard_voice, prepare_voice, voice_now, waiting_messages
from fat_fish.gateway.reply_schedule import WEB_PROGRESS_TYPE
from fat_fish.integrations.deepseek_tool_output import clean_reply
from fat_fish.memory.experience import contains_secret

_log = logging.getLogger(__name__)
PROGRESS_SECONDS = 6


def start_web_progress(event, proposed=None, *, activity="web",
                       system_message="联网查询仍在进行，完成后会发送结果。", allow_stopped=False):
    """One timer across intent detection, prefetch and model-driven reads."""
    if (event.get_extra('_ffa_platform_admission') is None
            or not event.get_extra('_ffa_platform_authorize')
            or event.get_extra('_ffa_web_progress_closed')
            or event.get_extra('_ffa_web_progress_task')):
        return
    loop = asyncio.get_running_loop()
    arrived = event.get_extra('_ffa_latest_arrival', loop.time())
    deadline = arrived + PROGRESS_SECONDS
    context = event.get_extra("_ffa_wait_context")
    voice = None
    if context is not None:
        async def compose_web():
            if ((not allow_stopped and event.is_stopped()) or event.get_extra("_ffa_reply_superseded")
                    or not await asyncio.to_thread(event.get_extra("_ffa_platform_authorize"))):
                return None
            return await compose(context, event.unified_msg_origin, event.get_platform_name(),
                                 event.get_extra("_ffa_persona_notes", ""), activity)

        voice = prepare_voice(compose_web, remaining=deadline - loop.time())
    task = loop.create_task(_send_web_progress(
        event, deadline, _progress_text(proposed), voice,
        activity=activity, system_message=system_message, allow_stopped=allow_stopped,
    ))
    task.add_done_callback(lambda _: discard_voice(voice))
    event.set_extra('_ffa_web_progress_task', task)


def _progress_text(text):
    if not isinstance(text, str):
        return ''
    text = ' '.join(clean_reply(text).splitlines()).strip()
    return text if len(text) <= 80 and '://' not in text and not contains_secret(text) else ''


async def _send_web_progress(event, deadline, text, voice=None, *, activity="web",
                             system_message="联网查询仍在进行，完成后会发送结果。", allow_stopped=False):
    try:
        await asyncio.sleep(max(0, deadline - asyncio.get_running_loop().time()))
        allowed = event.get_extra('_ffa_platform_authorize')
        web = event.get_extra('_ffa_webresearch')
        if (not allowed or not await asyncio.to_thread(allowed)
                or web is not None and not await asyncio.to_thread(web)
                or (not allow_stopped and event.is_stopped()) or event.get_extra('_ffa_web_progress_closed')
                or event.get_extra('_ffa_reply_superseded') or event.get_extra('_ffa_file_progress')
                or event.get_extra('_ffa_mutating_tool_started')):
            return
        from astrbot.api.event import MessageChain

        persona = voice_now(voice, event.get_extra("_ffa_persona_notes", ""), activity, text)
        developer = not event.get_extra('_ffa_daily_natural', False)
        event.set_extra('_ffa_web_progress_sending', True)
        for index, line in enumerate(waiting_messages(developer, system_message, persona)):
            if index and ((not allow_stopped and event.is_stopped()) or event.get_extra('_ffa_reply_superseded')
                          or not await asyncio.to_thread(allowed)
                          or web is not None and not await asyncio.to_thread(web)):
                break
            try:
                await event.send(MessageChain(type=WEB_PROGRESS_TYPE).message(line))
            except Exception as exc:
                _log.info('Web progress send unavailable: %s', type(exc).__name__)
    except Exception as exc:
        _log.info('Web progress unavailable: %s', type(exc).__name__)
    finally:
        event.set_extra('_ffa_web_progress_sending', False)


async def finish_web_progress(event):
    task = event.get_extra('_ffa_web_progress_task')
    if task is None or task is asyncio.current_task():
        return
    event.set_extra('_ffa_web_progress_closed', True)
    if not task.done():
        if not event.get_extra('_ffa_web_progress_sending', False):
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
