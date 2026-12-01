"""SnowLuma and OneBot capabilities exposed to the communication runtime."""
import asyncio
from contextvars import ContextVar
import json
import logging
import re
import secrets

from fat_fish.communication.model import Capability, ChatKind, MessageRetraction
from fat_fish.adapters.astrbot_communication import AstrBotCommunication, ONEBOT_NAME, convert
from fat_fish.adapters.onebot_retraction import OneBotRetractions, qq_id
from fat_fish.adapters.native_receipts import collect_receipts


logger = logging.getLogger(__name__)
_reply_receipts = ContextVar("ffa_onebot_reply_receipts", default=None)
_SEND_ACTIONS = frozenset({"send_msg", "send_private_msg", "send_group_msg",
                           "send_private_forward_msg", "send_group_forward_msg"})


def _message_id(data):
    receipt = data.get("message_id") if isinstance(data, dict) else None
    if type(receipt) in (int, str) and re.fullmatch(r"-?[1-9][0-9]{0,19}", str(receipt)):
        return str(receipt)
    return None


def _install_receipt_collection():
    from aiocqhttp.api_impl import UnifiedApi

    original = UnifiedApi.call_action
    if getattr(original, "_ffa_collect_receipts", False):
        return

    async def collected(api, action, **params):
        receipts = _reply_receipts.get()
        if receipts is None or receipts.transport is not api or action not in _SEND_ACTIONS:
            return await original(api, action, **params)
        try:
            result = await original(api, action, **params)
        except BaseException:
            receipts.record(None)
            raise
        receipts.record(_message_id(result))
        return result

    collected._ffa_collect_receipts = True
    UnifiedApi.call_action = collected


class OneBotCommunication(AstrBotCommunication):
    native_platform = ONEBOT_NAME
    requires_native_access = True

    capabilities = AstrBotCommunication.capabilities | {Capability.RETRACT}

    @staticmethod
    def collect_native_delivery(event):
        from aiocqhttp.api_impl import UnifiedApi

        api = getattr(getattr(event, "bot", None), "_api", None)
        if not isinstance(api, UnifiedApi):
            return None
        _install_receipt_collection()
        return collect_receipts(_reply_receipts, api)

    def __init__(self, address, bot, context):
        super().__init__(address, bot, context)
        self.retractions = (OneBotRetractions(address, bot, context)
                            if context and context.private_dir and context.retract_native else None)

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
        return not self.retractions or self.retractions.track(message)

    def is_recalled(self, message):
        return bool(self.retractions and self.retractions.is_recalled(
            message.conversation, message.sender.subject, message.message_id))

    def recalled_inputs(self, inputs):
        return any(self.is_recalled(item.message) for item in inputs)

    def filter_recalled_history(self, room, inputs, messages):
        return self.retractions.filter_history(room, inputs, messages) if self.retractions else messages

    async def reconcile_retractions(self, event, message, *, force=False):
        if self.retractions:
            await self.retractions.reconcile(message)

    def convert_retraction(self, notice):
        if not isinstance(notice, MessageRetraction):
            raise ValueError("Expected a correlated OneBot recall")
        return notice

    async def verify_retraction(self, notice):
        return bool(self.retractions and notice in self.retractions.verified and await self.healthy())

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

    async def reply_guarded(self, event, target, text, consume):
        from aiocqhttp.api_impl import ResultStore, WebSocketReverseApi
        from aiocqhttp.exceptions import NetworkError
        from astrbot.core.platform.astr_message_event import AstrMessageEvent

        from fat_fish.memory.reply_guard import Delivery

        if target.provider != self.address or target.bot != self.bot:
            return Delivery.REVOKED
        if target.kind is ChatKind.GROUP:
            action, route = "send_group_msg", "group_id"
        elif target.kind is ChatKind.PRIVATE:
            action, route = "send_private_msg", "user_id"
        else:
            return Delivery.REVOKED
        peer = qq_id(target.peer)
        self_id = qq_id(self.bot)
        adapter = self.context.platform_instance()
        if peer is None or self_id is None or adapter is None:
            return Delivery.REVOKED
        bot = adapter.get_client()
        api = getattr(getattr(bot, "_api", None), "_wsr_api", None)
        if getattr(event, "bot", None) is not bot or not isinstance(api, WebSocketReverseApi):
            return Delivery.REVOKED
        socket = api._api_clients.get(self.bot)
        if socket is None or not callable(getattr(socket, "_send", None)):
            return Delivery.REVOKED

        # Complete the Quart WebSocket accept before passing the protected text
        # to the native ASGI sender. Subscribe to the echo before it can arrive.
        try:
            await socket.accept()
        except (OSError, RuntimeError):
            return Delivery.UNKNOWN
        # The SDK routes replies through a process-wide echo store. Give each
        # protected request a nonce that other connected bots cannot predict.
        sequence = -secrets.randbelow(2**53 - 1) - 1
        payload = json.dumps({"action": action, "params": {
            route: int(peer), "self_id": int(self_id), "message": [{"type": "text", "data": {"text": text}}],
        }, "echo": {"seq": sequence}}, ensure_ascii=False)
        loop = asyncio.get_running_loop()
        acknowledgement = asyncio.Task(ResultStore.fetch(sequence, api._timeout_sec), loop=loop, eager_start=True)
        dispatch = None

        def transfer():
            nonlocal dispatch
            if api._api_clients.get(self.bot) is not socket:
                return False
            dispatch = asyncio.Task(socket._send(payload), loop=loop, eager_start=True)
            return True

        try:
            verdict = consume(transfer)
            if verdict is not Delivery.SUBMITTED or dispatch is None:
                return verdict
            await dispatch
            response = await acknowledgement
        except (OSError, NetworkError, RuntimeError, ValueError):
            return Delivery.UNKNOWN
        finally:
            tasks = tuple(task for task in (dispatch, acknowledgement) if task is not None)
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        if not isinstance(response, dict) or response.get("status") != "ok":
            return Delivery.UNKNOWN
        receipt = _message_id(response.get("data"))
        if receipt is None:
            return Delivery.UNKNOWN
        receipts = _reply_receipts.get()
        if receipts is not None and receipts.transport is bot._api:
            receipts.record(receipt)
        await AstrMessageEvent.send(event, event.plain_result(text))
        return Delivery.SUBMITTED

    async def ready_for_push(self, target):
        if not await self.healthy():
            return False
        bot = self.context.platform_instance().get_client()
        return (self.bot in getattr(bot, "_wsr_api_clients", {})
                and bool(getattr(bot, "_wsr_event_clients", ())))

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

    async def quote_context(self, event, message, author_allowed):
        if not message.reply_to:
            return "", []
        from fat_fish.adapters.qq_quote import resolve_quote_thread

        for part in event.get_messages():
            if type(part).__name__ == "Reply":
                room = message.conversation

                def message_allowed(ident, author):
                    return not self.retractions or not self.retractions.is_recalled(room, author, ident)

                return await resolve_quote_thread(event, part, author_allowed=author_allowed,
                                                  message_allowed=message_allowed)
        return "", []
