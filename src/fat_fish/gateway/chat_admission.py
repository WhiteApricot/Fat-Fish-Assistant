"""Establish trusted message admission before preparing a chat turn."""

import asyncio
import logging
import sqlite3

from fat_fish.communication.model import ChatKind

logger = logging.getLogger(__name__)


async def admit_chat(gateway, event, message, arrived, item):
    if gateway._stopping:
        event.set_extra("_ffa_inbox_retry", True)
        event.stop_event()
        return None
    admission = None
    timeline = event.get_extra("_ffa_lark_latency", None)
    if timeline is not None:
        timeline.mark("T2")
    try:
        runtime = gateway.communication()
        await gateway._configured_provider(runtime, message.conversation.provider, message.conversation.bot)
        slot = runtime.connections.get(message.conversation.provider)
        if event.get_extra("_ffa_inbox_token") is not None and (slot is None or not slot.enabled):
            event.set_extra("_ffa_inbox_retry", True)
            event.stop_event()
            return None
        if event.get_extra("_ffa_bili_native_completion") is not None:
            transport = event.get_extra("_ffa_bili_transport_live")
            if transport is None or not await asyncio.to_thread(transport):
                event.stop_event()
                return None
            ingress = await asyncio.to_thread(runtime.seen.delivery, "ingress", message.event_id)
            if ingress == "processing":
                reply_state = await asyncio.to_thread(
                    runtime.seen.delivery, "reply:" + message.conversation.storage_key, message.event_id + ":1")
                await runtime.finish_receive_async(
                    message, "uncertain" if reply_state or message.text.lstrip().startswith("/") else "retryable")
        if event.get_extra("_ffa_inbox_replay"):
            token = event.get_extra("_ffa_inbox_token")
            if await asyncio.to_thread(gateway._onebot_inbox.mutation_started, *token):
                await runtime.finish_receive_async(message, "uncertain")
                logger.warning("OneBot inbox skipped replay of an interrupted management mutation")
                event.stop_event()
                return None
            reply_state = await asyncio.to_thread(
                runtime.seen.delivery, "reply:" + message.conversation.storage_key, message.event_id + ":1",
            )
            if reply_state in {"submitted", "uncertain", "unknown"}:
                await runtime.finish_receive_async(
                    message, "completed" if reply_state == "submitted" else "uncertain",
                )
                event.stop_event()
                return None
            if await asyncio.to_thread(runtime.seen.delivery, "ingress", message.event_id) == "processing":
                await runtime.finish_receive_async(message, "retryable")
        observe_trace = getattr(slot.provider, "ingress_trace", None) if slot else None
        if observe_trace is not None:
            timeline = observe_trace(event, arrived)
        refresh_access = getattr(slot.provider, "refresh_native_access", None) if slot else None
        if refresh_access is not None and runtime.accepts(message):
            friend = await refresh_access(event, message, runtime.identities)
            if message.conversation.kind is ChatKind.PRIVATE and friend is not True:
                if friend is False:
                    await gateway._qq_friend_notice(runtime, event, message)
                else:
                    event.set_extra("_ffa_inbox_retry", True)
                event.stop_event()
                return None
        if await gateway._identity_command(runtime, message, event):
            return None
        if await gateway._group_whitelist_command(runtime, message, event):
            return None
        if runtime.accepts(message):
            provider = runtime.connections[message.conversation.provider].provider
            cache_voice = getattr(provider, "cache_unmentioned_voice", None)
            if cache_voice and cache_voice(event, message):
                await gateway._observe_new_account(runtime, message)
                room = message.conversation
                if (runtime.permissions.conversation(message.sender, room)
                        and runtime.seen.begin_delivery("ingress", message.event_id)):
                    try:
                        provider.observe(room, event.unified_msg_origin)
                        if provider.track_inbound(event, message):
                            stamp = runtime.identities.room_membership_signature(room)
                            if runtime.permissions.conversation(message.sender, room):
                                gateway.group_media.observe(event, stamp, room=room.storage_key, mentioned=False)
                    except BaseException:
                        runtime.finish_receive(message, "retryable")
                        raise
                    runtime.finish_receive(message, "completed")
                event.stop_event()
                if timeline is not None:
                    timeline.category = "voice"
                    timeline.log()
                return None
        room = message.conversation
        group_context = (
            room.kind is ChatKind.GROUP and room.bot not in message.mentions
            and item is not None and not message.media
        )
        admission_options = {"group_context": True} if group_context else {}
        admission = await runtime.admit_async(message, **admission_options)
        if admission is None and await gateway._observe_new_account(runtime, message):
            admission = await runtime.admit_async(message, **admission_options)
        if admission is not None:
            slot = runtime.connections[message.conversation.provider]
            observe = getattr(slot.provider, "observe", None)
            if observe is not None:
                observe(message.conversation, event.unified_msg_origin)
            track = getattr(slot.provider, "track_inbound", None)
            if track is not None and not await asyncio.to_thread(track, event, message):
                await runtime.finish_receive_async(message, "completed")
                admission = None
        if admission is not None and group_context and admission.mode == "mention":
            await gateway._participate(message, admission, event, context_only=True)
            await runtime.finish_receive_async(message, "completed")
            event.stop_event()
            if timeline is not None:
                timeline.log()
            return None
    except (AttributeError, KeyError, OSError, TypeError, ValueError, sqlite3.Error):
        event.set_extra("_ffa_inbox_retry", True)
        if admission is not None:
            await runtime.finish_receive_async(message, "retryable")
        admission = None
    except asyncio.CancelledError:
        if admission is not None:
            await runtime.finish_receive_async(message, "retryable")
        raise
    if admission is None:
        event.stop_event()
        if timeline is not None:
            timeline.log()
        return None
    if timeline is not None:
        timeline.mark("T3")

    return runtime, admission, timeline
