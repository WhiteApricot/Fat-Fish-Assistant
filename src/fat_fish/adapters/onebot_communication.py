"""SnowLuma and OneBot capabilities exposed to the communication runtime."""
import asyncio
import base64
import logging
import time
from collections import OrderedDict
from pathlib import Path
from threading import Lock

from fat_fish.communication.model import Capability, ChatKind, MessageRetraction, NotSubmitted
from fat_fish.adapters.astrbot_communication import AstrBotCommunication, ONEBOT_NAME, convert
from fat_fish.adapters.onebot_retraction import OneBotRetractions, qq_id


logger = logging.getLogger(__name__)


class OneBotCommunication(AstrBotCommunication):
    native_platform = ONEBOT_NAME
    requires_native_access = True

    capabilities = AstrBotCommunication.capabilities | {Capability.RETRACT, Capability.MEDIA, Capability.IMAGE}

    def __init__(self, address, bot, context):
        super().__init__(address, bot, context)
        self.retractions = (OneBotRetractions(address, bot, context)
                            if context and context.private_dir and context.retract_native else None)
        self._private_bili_cards = OrderedDict()
        self._private_bili_cards_lock = Lock()

    async def start(self):
        await super().start()
        if self.retractions and self.retractions.detach is None:
            self.retractions.attach(self.context.platform_instance())

    async def stop(self):
        if self.retractions and self.retractions.detach:
            self.retractions.detach()
            self.retractions.detach = None
        await super().stop()

    def track_inbound(self, event, message):
        if self.retractions and not self.retractions.track(message):
            return False
        room = message.conversation
        card_link = event.get_extra("_ffa_qq_bili_card_link")
        if card_link and room.kind is ChatKind.PRIVATE:
            key = (room.storage_key, message.sender.subject, message.message_id)
            with self._private_bili_cards_lock:
                self._private_bili_cards[key] = (time.monotonic() + 600, card_link)
                self._private_bili_cards.move_to_end(key)
                if len(self._private_bili_cards) > 128:
                    self._private_bili_cards.popitem(last=False)
        return True

    def is_recalled(self, message):
        return bool(self.retractions and self.retractions.is_recalled(
            message.conversation, message.sender.subject, message.message_id))

    def recalled_inputs(self, inputs):
        return any(self.is_recalled(item.message) for item in inputs)

    def filter_recalled_history(self, room, inputs, messages):
        return self.retractions.filter_history(room, inputs, messages) if self.retractions else messages

    def tracks_merged_history(self, room, inputs, message):
        return bool(self.retractions and self.retractions.tracks_history(room, inputs, message))

    async def reconcile_retractions(self, event, message, *, force=False):
        if self.retractions:
            await self.retractions.reconcile(message)

    def convert_retraction(self, notice):
        if not isinstance(notice, MessageRetraction):
            raise ValueError("Expected a correlated OneBot recall")
        return notice

    async def verify_retraction(self, notice):
        return bool(self.retractions and notice in self.retractions.verified and await self.healthy())

    async def reply_native(self, event, target, result, original_send):
        chain = getattr(result, "chain", None)
        if (not chain or not hasattr(event, "_parse_onebot_json")
                or any(type(part).__name__ not in {"Plain", "At", "Reply"} for part in chain)):
            return await original_send(result)
        from astrbot.core.platform.astr_message_event import AstrMessageEvent
        from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import AiocqhttpMessageEvent

        if not isinstance(event, AiocqhttpMessageEvent):
            return await original_send(result)
        group = event.get_group_id()
        peer = str(group or event.get_sender_id())
        if not peer.isascii() or not peer.isdecimal():
            return await original_send(result)
        segments = await event._parse_onebot_json(result)
        if not segments:
            return False
        action = "send_group_msg" if group else "send_private_msg"
        key = "group_id" if group else "user_id"
        receipt = await event.bot.call_action(
            action, **{key: int(peer)}, message=segments, self_id=int(self.bot),
        )
        await AstrMessageEvent.send(event, result)
        return receipt

    async def send_checked(self, target, message, allowed):
        if not message.media:
            return await super().send_checked(target, message, allowed)
        from fat_fish.external_platform.image_publication import MAX_PUBLICATION_IMAGES

        if (target.kind is not ChatKind.PRIVATE or self.outbound_origin(target) is None
                or qq_id(target.peer) is None or qq_id(self.bot) is None or message.mentions
                or len(message.media) > MAX_PUBLICATION_IMAGES or not await self.healthy()):
            raise NotSubmitted("Invalid OneBot private image route")
        def read_images():
            images = []
            for image in message.media:
                if image.kind != "image" or not image.reference or not Path(image.reference).is_absolute():
                    raise NotSubmitted("Expected a local OneBot preview image")
                with Path(image.reference).open("rb") as stream:
                    data = stream.read(1024 * 1024 + 1)
                if not 0 < len(data) <= 1024 * 1024:
                    raise NotSubmitted("OneBot image exceeds delivery size")
                images.append(data)
            return images

        images = await asyncio.to_thread(read_images)
        adapter = self.context.platform_instance()
        if adapter is None or not allowed():
            raise NotSubmitted("OneBot image delivery revoked")
        segments = [{"type": "text", "data": {"text": message.text}}] if message.text else []
        segments.extend({"type": "image", "data": {"file": "base64://" + base64.b64encode(data).decode("ascii")}}
                        for data in images)
        receipt = await asyncio.wait_for(adapter.get_client().call_action(
            "send_private_msg", user_id=int(target.peer), self_id=int(self.bot), message=segments,
        ), timeout=12)
        ident = receipt.get("message_id") if isinstance(receipt, dict) else None
        if isinstance(ident, bool) or not isinstance(ident, (str, int)) or not str(ident).lstrip("-").isdecimal():
            raise ConnectionError("OneBot image delivery receipt unavailable")

    async def send_friend_notice(self, event, message, text):
        raw = getattr(event.message_obj, "raw_message", None)
        args = {}
        if isinstance(raw, dict) and raw.get("sub_type") == "group":
            sender = raw.get("sender")
            group = qq_id(sender.get("group_id")) if isinstance(sender, dict) else None
            if (raw.get("post_type") == "message" and raw.get("message_type") == "private"
                    and qq_id(raw.get("self_id")) == self.bot
                    and qq_id(raw.get("user_id")) == message.sender.subject and group):
                args["group_id"] = int(group)
        await event.bot.call_action(
            "send_private_msg", user_id=int(message.sender.subject), self_id=int(self.bot),
            message=[{"type": "text", "data": {"text": text}}], **args,
        )

    async def refresh_native_access(self, event, message, identities):
        room, account = message.conversation, message.sender
        raw = getattr(event.message_obj, "raw_message", None)
        if room.kind is ChatKind.PRIVATE:
            try:
                friend = account.subject in await self.friends(event)
            except Exception as exc:
                logger.warning("QQ friendship lookup failed (%s)", type(exc).__name__)
                identities.set_native_access(account, room, allowed=False)
                return None
            identities.set_native_access(account, room, allowed=friend)
            return friend
        sender = raw.get("sender") if isinstance(raw, dict) else None
        is_moderator = (isinstance(sender, dict) and raw.get("post_type") == "message"
                        and raw.get("message_type") == "group"
                        and str(raw.get("group_id")) == room.peer
                        and str(raw.get("self_id")) == self.bot
                        and str(sender.get("user_id")) == account.subject
                        and sender.get("role") in {"owner", "admin"})
        if is_moderator:
            try:
                is_moderator = await self._group_role(event.bot, room, account.subject) in {"owner", "admin"}
            except Exception as exc:
                logger.warning("QQ group role lookup failed (%s)", type(exc).__name__)
                is_moderator = False
        identities.set_native_access(account, room, allowed=is_moderator)
        return None

    async def _group_role(self, bot, room, subject):
        native = await asyncio.wait_for(bot.call_action(
            "get_group_member_info", group_id=int(room.peer), user_id=int(subject),
            no_cache=True, self_id=int(self.bot)), 3)
        if (not isinstance(native, dict) or str(native.get("user_id")) != subject
                or str(native.get("group_id", room.peer)) != room.peer
                or native.get("role") not in {"owner", "admin", "member"}):
            raise ValueError("Invalid QQ group membership evidence")
        return native["role"]

    async def refresh_delivery_access(self, account, room, identities, *, delegated=False):
        adapter = self.context.platform_instance()
        if adapter is None:
            raise ConnectionError("QQ adapter is unavailable")
        bot = adapter.get_client()
        if room.kind is ChatKind.PRIVATE:
            allowed = account.subject in await self._friends(bot)
        elif delegated:
            allowed = await self._group_role(bot, room, account.subject) in {"owner", "admin"}
        else:
            return
        identities.set_native_access(account, room, allowed=allowed)

    async def ready_for_push(self, target):
        if not await self.healthy():
            return False
        bot = self.context.platform_instance().get_client()
        return (self.bot in getattr(bot, "_wsr_api_clients", {})
                and bool(getattr(bot, "_wsr_event_clients", ())))

    async def policy_labels(self, groups, accounts):
        if not await self.healthy():
            return {}, {}
        client = self.context.platform_instance().get_client()

        async def names(action, wanted, id_key, *name_keys):
            if not wanted:
                return {}
            rows = await client.call_action(action, self_id=int(self.bot))
            if not isinstance(rows, list):
                return {}
            names = {}
            for row in rows:
                if not isinstance(row, dict) or (subject := str(row.get(id_key, ""))) not in wanted:
                    continue
                label = next((row[key] for key in name_keys if isinstance(row.get(key), str) and row[key].strip()), "")
                if label:
                    names[subject] = label
            return names

        groups_found, accounts_found = await asyncio.gather(
            names("get_group_list", set(groups), "group_id", "group_name"),
            names("get_friend_list", set(accounts), "user_id", "remark", "nickname"),
            return_exceptions=True,
        )
        return (groups_found if isinstance(groups_found, dict) else {},
                accounts_found if isinstance(accounts_found, dict) else {})

    async def group_members(self, event, message):
        from fat_fish.adapters.group_platform import GroupPlatform

        if not hasattr(self, "_groups"):
            self._groups = GroupPlatform()
        return await self._groups.roster(message.conversation.peer, event.bot)

    async def friends(self, event):
        return await self._friends(event.bot)

    async def _friends(self, bot):
        rows = await asyncio.wait_for(bot.call_action("get_friend_list", self_id=int(self.bot)), 5)
        if not isinstance(rows, list):
            raise ValueError("Malformed friend list")
        if any(not isinstance(row, dict) or not str(row.get("user_id", "")).isdecimal() for row in rows):
            raise ValueError("Malformed friend list entry")
        return tuple(str(row["user_id"]) for row in rows)

    async def recall_message(self, event, message_id):
        if not str(message_id).lstrip("-").isdecimal():
            raise ValueError("Invalid OneBot message ID")
        return await event.bot.call_action("delete_msg", message_id=int(message_id))

    async def resolve_forward(self, event, ident):
        return await event.bot.call_action("get_forward_msg", id=ident)

    async def prepare_media(self, event, message, allowed, author_allowed):
        from fat_fish.integrations.forwards import recover_forward_components

        recover_forward_components(event)
        parts = event.get_messages()
        if message.reply_to:
            quote, images = await self.quote_context(event, message, author_allowed)
            if not quote or not allowed():
                raise PermissionError("Quote could not be verified in this conversation")
            event.set_extra("_ffa_quoted_context", quote)
            if images:
                from astrbot.api.message_components import Image

                present = {getattr(part, "url", None) or getattr(part, "file", None) for part in parts}
                parts.extend(Image(file=ref, url=ref) for ref in dict.fromkeys(images) if ref not in present)

    async def verify_private_bot_quote(self, event, message):
        if message.conversation.kind is not ChatKind.PRIVATE:
            return None
        event.set_extra("_ffa_verified_bot_quote", None)
        await self.quote_context(event, message, lambda sender: sender == self.bot, direct_only=True)
        return event.get_extra("_ffa_verified_bot_quote")

    async def quote_context(self, event, message, author_allowed, *, direct_only=False):
        if not message.reply_to:
            return "", []
        from fat_fish.adapters.qq_quote import resolve_quote_thread

        for part in event.get_messages():
            if type(part).__name__ == "Reply":
                room = message.conversation

                def message_allowed(ident, author):
                    return not self.retractions or not self.retractions.is_recalled(room, author, ident)

                def known_card(ident, author):
                    with self._private_bili_cards_lock:
                        card = self._private_bili_cards.get((room.storage_key, author, ident))
                    return card[1] if card and time.monotonic() < card[0] else None

                return await resolve_quote_thread(event, part, author_allowed=author_allowed,
                                                  message_allowed=message_allowed, direct_only=direct_only,
                                                  known_card=known_card)
        return "", []
