"""Use the active AstrBot conversation for web reply phrasing and progress."""

import asyncio
import logging

from fat_fish.commands.progress import waiting_messages
from fat_fish.gateway.reply_schedule import WEB_PROGRESS_TYPE
from fat_fish.integrations.deepseek_tool_output import clean_reply, user_feedback
from fat_fish.memory.experience import contains_secret

_log = logging.getLogger(__name__)
PROGRESS_SECONDS = 6


def start_web_progress(event, proposed=None):
    """One timer across intent detection, prefetch and model-driven reads."""
    if (event.get_extra('_ffa_platform_admission') is None
            or not event.get_extra('_ffa_platform_authorize')
            or event.get_extra('_ffa_web_progress_closed')
            or event.get_extra('_ffa_web_progress_task')):
        return
    loop = asyncio.get_running_loop()
    arrived = event.get_extra('_ffa_latest_arrival', loop.time())
    task = loop.create_task(_send_web_progress(event, arrived + PROGRESS_SECONDS, _progress_text(proposed)))
    event.set_extra('_ffa_web_progress_task', task)


def _progress_text(text):
    if not isinstance(text, str):
        return ''
    text = ' '.join(clean_reply(text).splitlines()).strip()
    return text if len(text) <= 80 and '://' not in text and not contains_secret(text) else ''


async def _send_web_progress(event, deadline, text):
    try:
        await asyncio.sleep(max(0, deadline - asyncio.get_running_loop().time()))
        allowed = event.get_extra('_ffa_platform_authorize')
        web = event.get_extra('_ffa_webresearch')
        if (not allowed or not await asyncio.to_thread(allowed)
                or web is not None and not await asyncio.to_thread(web)
                or event.is_stopped() or event.get_extra('_ffa_web_progress_closed')
                or event.get_extra('_ffa_reply_superseded') or event.get_extra('_ffa_file_progress')
                or event.get_extra('_ffa_mutating_tool_started')):
            return
        from astrbot.api.event import MessageChain

        persona = text or user_feedback(event, "我还在核对，稍等一下。")
        developer = not event.get_extra('_ffa_daily_natural', False)
        event.set_extra('_ffa_web_progress_sending', True)
        for index, line in enumerate(waiting_messages(developer, "联网查询仍在进行，完成后会发送结果。", persona)):
            if index and (event.is_stopped() or event.get_extra('_ffa_reply_superseded')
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
