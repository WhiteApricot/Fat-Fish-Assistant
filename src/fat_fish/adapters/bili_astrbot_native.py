"""Bilibili private events for the shared AstrBot conversation pipeline."""
from fat_fish.communication.model import NativeReplyReceipt, NotSubmitted
from fat_fish.external_platform.bili_plain_text import bili_plain_text


def create_chat_event(message, publisher, reader, completion):
    from astrbot.api.message_components import Plain
    from astrbot.core.platform.astr_message_event import AstrMessageEvent
    from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
    from astrbot.core.platform.message_type import MessageType
    from astrbot.core.platform.platform_metadata import PlatformMetadata

    room = message.conversation
    payload = AstrBotMessage()
    payload.type = MessageType.FRIEND_MESSAGE
    payload.self_id = room.bot
    payload.sender = MessageMember(message.sender.subject)
    payload.session_id = f"{room.bot}/{room.peer}"
    payload.message_id = message.message_id
    payload.timestamp = message.timestamp
    payload.message_str = message.text
    payload.message = [Plain(message.text)]
    payload.raw_message = None
    meta = PlatformMetadata(
        "bilibili", "Bilibili private chat", room.provider.instance,
        support_streaming_message=False, support_proactive_message=False,
    )

    class BiliChatEvent(AstrMessageEvent):
        # The native transport is reachable only through the verified Core send hook.
        async def send(self, result):
            return False

        async def fenced_send(self, result, allowed):
            material = result.get_plain_text() if hasattr(result, "get_plain_text") else result
            body = bili_plain_text(material) if isinstance(material, str) else ""
            if not body and getattr(result, "chain", None):
                body = "B 站私信暂时无法发送这类附件。"
            if not body or not await allowed(preflight=True):
                raise NotSubmitted("Bilibili private reply unavailable")
            if len(body.encode("utf-16-le")) > 600:
                body = body.encode("utf-16-le")[:598].decode("utf-16-le", errors="ignore") + "…"
            ident, timestamp = await publisher.reply(room.peer, body, allowed)
            self.native_reply = ident, body, timestamp
            return NativeReplyReceipt(ident, False)

        async def verify_fenced_reply(self, receipt):
            ident, body, timestamp = self.native_reply
            return (receipt.message_id == ident
                    and await reader.verify_reply(room.peer, ident, body, timestamp))

    event = BiliChatEvent(message.text, payload, meta, payload.session_id)
    event.set_extra("_ffa_bili_native_completion", completion)
    event.set_extra("_ffa_single_native_reply", True)
    return event

