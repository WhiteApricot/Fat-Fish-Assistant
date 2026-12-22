"""Xiaohongshu private and group events for the shared AstrBot conversation pipeline."""
import asyncio
import random

from fat_fish.communication.model import ChatKind, NativeReplyReceipt, NotSubmitted


def _chunk_bubble(body, limit=900):
    text = str(body or "").strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]
    chunks = []
    current = ""
    for line in text.splitlines():
        if not current:
            current = line
        elif len(current) + 1 + len(line) <= limit:
            current += "\n" + line
        else:
            if current.strip():
                chunks.append(current.strip())
            current = line
        while len(current) > limit:
            chunks.append(current[:limit - 1] + "…")
            current = current[limit - 1:]
    if current.strip():
        chunks.append(current.strip())
    return chunks


def _split_bubbles(body):
    return _chunk_bubble(body)


def create_chat_event(message, provider, completion, *, note_link=None, note_title=None,
                      image_urls=(), voice_url=None, reply_to=None, quoted_sender=None, quote_text=None):
    from astrbot.api.message_components import At, Image, Plain, Record, Reply
    from astrbot.core.platform.astr_message_event import AstrMessageEvent
    from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
    from astrbot.core.platform.message_type import MessageType
    from astrbot.core.platform.platform_metadata import PlatformMetadata

    room = message.conversation
    is_group = room.kind is ChatKind.GROUP
    payload = AstrBotMessage()
    payload.type = MessageType.GROUP_MESSAGE if is_group else MessageType.FRIEND_MESSAGE
    payload.self_id = room.bot
    payload.sender = MessageMember(message.sender.subject)
    if is_group:
        payload.group_id = room.peer
        payload.session_id = f"{room.bot}/group/{room.peer}"
    else:
        payload.session_id = f"{room.bot}/{room.peer}"
    payload.message_id = message.message_id
    payload.timestamp = message.timestamp
    payload.message_str = message.text
    parts = []
    if reply_to:
        reply_comp = Reply(
            id=str(reply_to),
            chain=[Plain(quote_text)] if quote_text else [],
            sender_id=str(quoted_sender) if quoted_sender else None,
            message_str=quote_text or "",
        )
        parts.append(reply_comp)
    for uid in getattr(message, "mentions", ()) or ():
        if uid:
            parts.append(At(qq=str(uid)))
    if message.text:
        parts.append(Plain(message.text))
    for url in image_urls or ():
        if isinstance(url, str) and url.startswith("https://"):
            parts.append(Image.fromURL(url))
    if isinstance(voice_url, str) and voice_url.startswith("https://"):
        parts.append(Record.fromURL(voice_url))
    payload.message = parts or [Plain(message.text)]
    payload.raw_message = None
    meta = PlatformMetadata(
        "xhs", "Xiaohongshu chat", room.provider.instance,
        support_streaming_message=False, support_proactive_message=False,
    )

    class XhsChatEvent(AstrMessageEvent):
        # The native transport is reachable only through the verified Core send hook.
        async def send(self, result):
            return False

        async def fenced_send(self, result, allowed):
            chain = getattr(result, "chain", None)
            if isinstance(chain, (list, tuple)):
                raw_parts = [str(part.text).strip() for part in chain
                             if type(part).__name__ == "Plain"
                             and isinstance(getattr(part, "text", None), str)
                             and str(part.text).strip()]
                bubbles = [chunk for part in raw_parts for chunk in _chunk_bubble(part)]
            else:
                material = result.get_plain_text() if hasattr(result, "get_plain_text") else result
                body = str(material or "").strip() if isinstance(material, str) else ""
                bubbles = _chunk_bubble(body)
            if not bubbles and chain:
                bubbles = ["小红书暂不支持发送图片或附件。"]
            if not bubbles or not await allowed(preflight=True):
                raise NotSubmitted("Xiaohongshu reply unavailable")
            target_kind = "group" if is_group else "private"
            receipt = None
            for idx, bubble in enumerate(bubbles):
                if idx > 0:
                    await asyncio.sleep(random.uniform(1.0, 2.0))
                receipt = await provider.send_text(room.peer, bubble, kind=target_kind)
            self.native_receipt = receipt
            ok = bool(receipt and (receipt.get("verified") or receipt.get("cleared")))
            return NativeReplyReceipt(str((receipt or {}).get("store_id") or message.message_id), ok)

        async def verify_fenced_reply(self, receipt):
            stored = getattr(self, "native_receipt", None)
            return bool(stored and (stored.get("verified") or stored.get("cleared")))

    event = XhsChatEvent(message.text, payload, meta, payload.session_id)
    event.set_extra("_ffa_native_completion", completion)
    if note_link:
        event.set_extra("_ffa_qq_xhs_card_link", note_link)
    if note_title:
        event.set_extra("_ffa_xhs_card_title", note_title)
    if quote_text:
        event.set_extra("_ffa_verified_own_quote", quote_text)
        event.set_extra("_ffa_xhs_quote_context", quote_text)
    return event
