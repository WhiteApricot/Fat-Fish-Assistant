"""Convert authenticated AstrBot messages and wrap the native send surface."""
import re
import time

from fat_fish.communication.model import (
    Account, AdapterManifest, Capability, ChatKind, Conversation, Media, MessageEvent, NotSubmitted, ProviderId,
)

QQ = ProviderId("qq", "feiyu-onebot")
ONEBOT_NAME = "aiocqhttp"
ADAPTER_ID = "astrbot"


def filter_native_chat_outline(record):
    """Suppress message outlines at the fixed host's user-chat logging boundary."""
    return not (getattr(record, "category", None) == "user_chat"
                and getattr(record, "platform_type", None) in {ONEBOT_NAME, "qq", "lark", "bilibili", "xhs"})


def provider_id(event):
    platform = event.get_platform_name()
    return ProviderId("qq" if platform == ONEBOT_NAME else platform, event.get_platform_id())


def _id(value):
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError("Missing message identity")
    return str(value)


def _components(event, is_onebot):
    mentions, media = [], []
    reply = quoted_sender = None
    for part in event.get_messages():
        kind = type(part).__name__
        if kind == "At":
            target = getattr(part, "qq", None)
            if isinstance(target, (str, int)) and not isinstance(target, bool) and target != "":
                mentions.append(str(target))
        elif kind == "Reply":
            target = getattr(part, "id", None)
            if isinstance(target, (str, int)) and not isinstance(target, bool) and target != "":
                reply = str(target)
                author = getattr(part, "sender_id", None)
                quoted_sender = str(author) if isinstance(author, (str, int)) and not isinstance(author, bool) and author != "" else None
        elif kind in {"Image", "Record", "Video", "File", "Forward", "Node", "Nodes"}:
            # AstrBot File.file may download the attachment. Read its stored reference.
            fields = ("id", "url", "file_") if kind == "File" else ("id", "url", "file")
            reference = next((value for name in fields
                              if isinstance(value := getattr(part, name, None), (str, int))
                              and not isinstance(value, bool) and value != ""), None)
            content_type = getattr(part, "mime_type", None)
            filename = getattr(part, "name", None) or getattr(part, "filename", None)
            media.append(Media(kind.lower(), str(reference) if reference is not None else None,
                               content_type if isinstance(content_type, str) else None,
                               filename if isinstance(filename, str) else None))
    if is_onebot:
        raw = getattr(event.message_obj, "raw_message", None)
        parts = raw.get("message") if isinstance(raw, dict) else None
        for part in parts if isinstance(parts, list) else ():
            if isinstance(part, dict) and isinstance(part.get("data"), dict):
                if part.get("type") == "at":
                    value = str(part["data"].get("qq", ""))
                    if value.isascii() and value.isdecimal():
                        mentions.append(value)
                if part.get("type") == "reply" and reply is None:
                    value = str(part["data"].get("id", ""))
                    reply = value or None
    return tuple(dict.fromkeys(mentions)), reply, tuple(media), quoted_sender


def convert(event):
    provider = provider_id(event)
    sender = Account(provider, _id(event.get_sender_id()))
    kind = ChatKind.PRIVATE if event.is_private_chat() else ChatKind.GROUP
    peer = sender.subject if kind is ChatKind.PRIVATE else _id(event.get_group_id())
    native_session = event.get_session_id() if hasattr(event, "get_session_id") else getattr(event, "session_id", peer)
    thread = "dm" if provider.platform in {"bilibili", "xhs"} and kind is ChatKind.PRIVATE else _id(native_session or peer)
    conversation = Conversation(provider, _id(event.get_self_id()), kind, peer, thread)
    is_onebot = event.get_platform_name() == ONEBOT_NAME
    if is_onebot:
        from fat_fish.integrations.forwards import recover_forward_components

        recover_forward_components(event)
    mentions, reply, media, quoted_sender = _components(event, is_onebot)
    native_chat = None
    if provider.platform == "lark":
        native = getattr(event.message_obj, "raw_message", None)
        parent = getattr(native, "parent_id", None)
        if not reply and isinstance(parent, str) and parent:
            reply = parent
        chat = getattr(native, "chat_id", None)
        if (kind is ChatKind.PRIVATE and getattr(native, "chat_type", None) == "p2p"
                and getattr(native, "message_id", None) == event.message_obj.message_id
                and isinstance(chat, str) and re.fullmatch(r"oc_[A-Za-z0-9_-]{1,120}", chat)):
            native_chat = chat
    timestamp = float(getattr(event.message_obj, "timestamp", time.time()))
    text = event.message_str
    if is_onebot:
        from fat_fish.integrations.qq_bili_card import normalize_cards
        from fat_fish.integrations.qq_xhs_card import normalize_xhs_card

        text = normalize_xhs_card(event) or normalize_cards(event)
    if provider.platform == "lark" and mentions:
        parts = event.get_messages()
        if all(type(part).__name__ in {"Plain", "At"} for part in parts):
            command = "".join(part.text for part in parts if type(part).__name__ == "Plain").strip()
            if command.startswith(("/blacklist ", "/role moderator-add", "/role moderator-remove")):
                text = command
    return MessageEvent(conversation, sender, _id(event.message_obj.message_id),
                        timestamp, text, mentions, reply, media,
                        quoted_sender=quoted_sender, adapter_id=ADAPTER_ID, native_chat_id=native_chat)


def create_provider(address, bot, context, config):
    if address.platform == "lark":
        from fat_fish.adapters.lark_communication import LarkCommunication

        return LarkCommunication(address, bot, context)
    if address.platform == "qq":
        from fat_fish.adapters.onebot_communication import OneBotCommunication

        return OneBotCommunication(address, bot, context)
    return AstrBotCommunication(address, bot, context)


class AstrBotCommunication:
    """Host-owned wrapper. The platform adapter keeps its native connection."""

    capabilities = frozenset({Capability.TEXT, Capability.PUSH, Capability.DIRECT_MESSAGE, Capability.GROUP_MESSAGE})
    verification_capabilities = frozenset({"private-message"})
    native_platform = None

    def __init__(self, address, bot, context):
        self.address = address
        self.manifest = AdapterManifest(ADAPTER_ID, "1", 1, address, self.capabilities)
        self.bot = bot
        self.context = context
        self.routes = {}
        self.origins = {}
        self._detach_ingress_clock = None

    async def start(self):
        if not await self.healthy():
            raise ConnectionError("Native adapter unavailable")
        adapter = self.context.platform_instance()
        commit = getattr(adapter, "commit_event", None)
        if callable(commit) and self._detach_ingress_clock is None:
            previous = vars(adapter).get("commit_event")

            def observed(event):
                if event.get_extra("_ffa_ingress_monotonic") is None:
                    event.set_extra("_ffa_ingress_monotonic", time.monotonic())
                return commit(event)

            def detach():
                if getattr(adapter, "commit_event", None) is observed:
                    if previous is None:
                        del adapter.commit_event
                    else:
                        adapter.commit_event = previous

            adapter.commit_event = observed
            self._detach_ingress_clock = detach

    async def stop(self):
        # The FFA gate stops dispatch; AstrBot owns the physical connection.
        if self._detach_ingress_clock is not None:
            self._detach_ingress_clock()
            self._detach_ingress_clock = None
        self.routes.clear()
        self.origins.clear()

    async def healthy(self):
        adapter = self.context.platform_instance()
        platform = self.native_platform or self.address.platform
        if adapter is None or adapter.meta().name != platform:
            return False
        if platform == "lark":
            # AstrBot may put a display name in events until it fetches the real bot ID.
            return getattr(adapter, "bot_open_id", None) == self.bot
        return True

    async def verify_account(self, message):
        """Accept a proof only from the authenticated direct-message adapter ingress."""
        room = message.conversation
        if (room.provider == self.address and room.bot == self.bot and room.kind is ChatKind.PRIVATE
                and message.sender.subject != self.bot and not message.reply_to and not message.media
                and await self.healthy()):
            return message.sender
        return None

    def observe(self, conversation, origin):
        expected = "FriendMessage" if conversation.kind is ChatKind.PRIVATE else "GroupMessage"
        if origin != f"{self.address.instance}:{expected}:{conversation.thread}":
            raise ValueError("Native conversation mismatch")
        known = self.origins.get(origin)
        if known is not None and known != conversation:
            raise ValueError("Native conversation collision")
        self.origins[origin] = conversation
        self.routes[conversation] = origin

    async def send(self, target, message):
        return await self.send_checked(target, message, lambda: True)

    async def prepare_media(self, event, message, allowed, author_allowed):
        if self.address.platform != "lark" or not message.reply_to:
            return
        from fat_fish.adapters.lark_quote import quote_context

        quote = await quote_context(event, message, author_allowed, allowed,
                                    image_visible=getattr(self, "publication_image_visible", None))
        if not allowed():
            raise PermissionError("Quote authorization revoked")
        if not quote:
            parts = event.get_messages()
            parts[:] = [part for part in parts if type(part).__name__ != "Reply"]
        event.set_extra("_ffa_quoted_context", quote or "用户明确引用了一条消息，但未能核实其内容。请勿猜测引用原文。")

    async def reply_native(self, event, target, result, original_send):
        if self.address.platform != "lark" or not hasattr(result, "chain") or not result.chain:
            return await original_send(result)
        if any(type(part).__name__ not in {"Plain", "At", "Reply"} for part in result.chain):
            return await original_send(result)
        if any(type(part).__name__ == "Reply" and str(part.id) != str(event.message_obj.message_id)
               for part in result.chain):
            return await original_send(result)
        from astrbot.core.platform.astr_message_event import AstrMessageEvent

        result = result.derive([part for part in result.chain if type(part).__name__ != "Reply"])
        if result.chain:
            from fat_fish.integrations.native_delivery import send_authorized
            if not await send_authorized(self.context.send_native, self.routes[target], result):
                raise ConnectionError("Native adapter rejected delivery")
            await AstrMessageEvent.send(event, result)

    async def send_checked(self, target, message, allowed):
        origin = self.outbound_origin(target)
        if origin is None:
            raise NotSubmitted("Native conversation has not been verified")

        from astrbot.api.event import MessageChain
        from astrbot.api.message_components import At, Plain

        chain = MessageChain()
        chain.chain = [*(At(qq=subject) for subject in message.mentions), Plain(message.text)]
        if not allowed():
            raise NotSubmitted("Target authorization revoked")
        from fat_fish.integrations.native_delivery import send_authorized
        if not await send_authorized(self.context.send_native, origin, chain):
            raise ConnectionError("Native adapter rejected delivery")

    def observed_private_rooms(self, account):
        if account.provider != self.address:
            return ()
        return tuple(room for room in self.routes if room.kind is ChatKind.PRIVATE and room.peer == account.subject)

    def outbound_origin(self, target):
        return self.routes.get(target)
