"""Pre-compose a scoped waiting message without making the delivery timer wait for a model."""
import asyncio
import logging

from .usage_mode import system_text

_log = logging.getLogger(__name__)
_ENDING = "。！？!?.,，、~～…；;：: \t\n"
_ACTIVITIES = {
    "web": ("查阅联网资料", "我还在翻资料，再给我一点点时间"),
    "search": ("在 B 站查资料", "我还在 B 站翻找呢，等我一下"),
    "explore": ("在 B 站探索内容", "我还在 B 站逛呢，看完就回来跟你聊"),
    "xhs": ("在小红书查看笔记", "我还在翻小红书笔记呢，等我一下"),
    "work": ("等待电脑任务结果", "我还在盯着电脑那边，有结果就来告诉你"),
    "cancel": ("等电脑确认取消任务", "我还在等电脑那边确认停下来"),
    "file": ("等待电脑文件送达", "我还在等文件传过来呢"),
}


async def compose(context, origin, platform, notes, activity):
    """No history, task text, filenames, URLs or generated output are shared across requests."""
    from fat_fish.persona.persona_reply import render

    text = await render(
        context, origin, platform, {"正在进行": _ACTIVITIES[activity][0]}, notes=notes,
        instructions=("按当前人格给正在等你的聊天对象捎一句自然、有你自己语气的短消息。"
                      "只让对方知道事情还在进行，别复述操作名或系统提示，不要声称有结果、承诺时间、"
                      "编造细节或提及任何隐私。只说一句话，约二十个字，句末不要标点，不要 Markdown。"),
        require_persona=True)
    return notes, text


async def compose_for_room(gateway, room, principal, activity):
    from fat_fish.communication.model import ChatKind
    from fat_fish.persona.persona_settings import effective_notes

    private = room.kind == ChatKind.PRIVATE
    kind = "FriendMessage" if private else "GroupMessage"
    origin = f"{room.provider.instance}:{kind}:{room.thread}"
    platform = "aiocqhttp" if room.provider.platform == "qq" else room.provider.platform
    notes = effective_notes(await asyncio.to_thread(gateway.chat_settings.read), principal,
                            "" if private else room.storage_key)
    return await compose(gateway.context, origin, platform, notes, activity)


def prepare_voice(factory, *, remaining=6):
    if remaining < 0.5:
        return None

    async def run():
        try:
            # Avoid a model request for operations which complete almost immediately.
            await asyncio.sleep(min(0.6, remaining / 5))
            return await factory()
        except Exception as exc:
            _log.info("Waiting voice unavailable (%s)", type(exc).__name__)
            return None

    return asyncio.create_task(run())


def discard_voice(task):
    if task and not task.done():
        task.cancel()


def voice_now(task, notes, activity, proposed=""):
    from fat_fish.memory.experience import sensitive_information
    from fat_fish.persona.private_persona import apply_affix

    # A slow provider must never extend the six-second deadline.
    discard_voice(task)
    result = task.result() if task and task.done() and not task.cancelled() else None
    if result and result[0] == notes:
        value = result[1]
        if (isinstance(value, str) and 0 < len(value) <= 80 and not any(
                token in value for token in ("\n", "【系统】", "://", "`", "<", ">"))
                and not sensitive_information(value) and value.rstrip(_ENDING)):
            return value.rstrip(_ENDING)
    return apply_affix(proposed.rstrip(_ENDING) or _ACTIVITIES[activity][1], notes).rstrip(_ENDING)


def waiting_messages(developer: bool, system: str, persona: str) -> tuple[str, ...]:
    voice = persona.strip().removeprefix("【系统】").strip().rstrip(_ENDING) or "还在忙呢，等我一下"
    return (system_text(system), voice) if developer else (voice,)
