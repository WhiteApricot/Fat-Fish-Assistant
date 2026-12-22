"""Resolve owner publication and discovery intent before ordinary chat dispatch."""

import asyncio
from dataclasses import dataclass, replace
import logging
import sqlite3
import time

from collections.abc import Callable

from fat_fish.communication.model import Account
from fat_fish.core.identity import Role
from fat_fish.gateway.publication_request import (
    PublicationIntent, bili_publication_context, classify_natural_publication,
    explicit_publication_revision, publication_candidate,
)
from fat_fish.gateway.media_ingress import UnsupportedMedia

logger = logging.getLogger(__name__)


@dataclass
class PreparedChat:
    words: list[str]
    media: Callable | None
    author_allowed: Callable[[str], bool]
    photo_candidate: tuple | None
    publication_quote_ready: bool


import re as _re

_CN_IMAGE_DIGITS = {
    "1": "1", "一": "1",
    "2": "2", "二": "2", "两": "2",
    "3": "3", "三": "3",
    "4": "4", "四": "4",
    "5": "5", "五": "5",
    "6": "6", "六": "6",
    "7": "7", "七": "7",
    "8": "8", "八": "8",
    "9": "9", "九": "9",
}


def _parse_xhs_image_index(text: str) -> str | None:
    if not text:
        return None
    m = _re.search(r"第\s*([1-9一二三四五六七八九两])\s*张(?:图|片)?|图\s*([1-9一二三四五六七八九两])", text)
    if m:
        raw = m.group(1) or m.group(2)
        return _CN_IMAGE_DIGITS.get(raw)
    if _re.search(r"首图|封面图?", text):
        return "1"
    return None


async def prepare_chat(self, event, message, runtime, slot, admission, pending, allowed, source_message, turn,
                       *, private) -> PreparedChat | None:
    """Return the resolved command and prepared source, or consume the event."""
    words = message.text.strip().split()
    media = getattr(slot.provider, "prepare_media", None)

    def author_allowed(subject):
        if subject == message.conversation.bot:
            return True
        try:
            account = Account(message.conversation.provider, subject)
        except ValueError:
            return False
        return (runtime.identities.resolve_principal(account)[1] != Role.BLOCKED
                and not runtime.identities.is_room_blocked(message.conversation, account))

    if private and admission.role == Role.OWNER and words and not words[0].startswith("/"):
        from fat_fish.external_platform.xhs_notes import shared_note
        card_link = event.get_extra("_ffa_qq_xhs_card_link")
        if not card_link and turn:
            card_links = tuple(dict.fromkeys(
                item_link for item in turn.items
                if (item_link := item.native.get_extra("_ffa_qq_xhs_card_link"))
            ))
            if len(card_links) == 1:
                card_link = card_links[0]
        link = card_link or shared_note(message.text)
        reply_to = getattr(message, "reply_to", None)
        if not link and reply_to and self.xhs.browser and self.xhs.enabled():
            from fat_fish.integrations.qq_xhs_card import quoted_xhs_link
            quoted_link = await quoted_xhs_link(event, reply_to)
            if isinstance(quoted_link, str):
                remember_xhs = getattr(self, "_remember_xhs_source", None)
                if callable(remember_xhs):
                    try:
                        remember_xhs(message, admission.principal_id, quoted_link, message_ids=(reply_to,))
                    except TypeError:
                        remember_xhs(message, admission.principal_id, quoted_link)
                idx = _parse_xhs_image_index(message.text)
                if idx is not None:
                    event.set_extra("_ffa_xhs_card_prefetch", (runtime, message, admission, ("/xhs", "image", quoted_link, idx)))
                    return PreparedChat(words, media, author_allowed, None, False)
                if _re.search(r"更多评论|多看.{0,4}评论|展开评论|评论区还有|看看评论区", message.text):
                    event.set_extra("_ffa_xhs_card_prefetch", (runtime, message, admission, ("/xhs", "comments", quoted_link, "3")))
                    return PreparedChat(words, media, author_allowed, None, False)
                event.set_extra("_ffa_xhs_card_prefetch", (runtime, message, admission, ("/xhs", "shared", quoted_link)))
                return PreparedChat(words, media, author_allowed, None, False)
        if isinstance(link, str) and self.xhs.browser and self.xhs.enabled():
            remember_xhs = getattr(self, "_remember_xhs_source", None)
            if callable(remember_xhs):
                turn_ids = tuple(item.message.message_id for item in turn.items if getattr(item.message, "message_id", None)) if turn else ()
                try:
                    remember_xhs(message, admission.principal_id, link, message_ids=turn_ids)
                except TypeError:
                    remember_xhs(message, admission.principal_id, link)
            event.set_extra("_ffa_xhs_card_prefetch", (runtime, message, admission, ("/xhs", "shared", link)))
            return PreparedChat(words, media, author_allowed, None, False)
        if self.xhs.browser and self.xhs.enabled():
            recent_fn = getattr(self, "_recent_xhs_source", None)
            if callable(recent_fn):
                try:
                    recent = recent_fn(message, admission.principal_id, reply_to=reply_to)
                except TypeError:
                    recent = recent_fn(message, admission.principal_id)
            else:
                recent = None
            if isinstance(recent, str):
                idx = _parse_xhs_image_index(message.text)
                if idx is not None:
                    event.set_extra("_ffa_xhs_card_prefetch", (runtime, message, admission, ("/xhs", "image", recent, idx)))
                    return PreparedChat(words, media, author_allowed, None, False)
                if _re.search(r"更多评论|多看.{0,4}评论|展开评论|评论区还有|看看评论区", message.text):
                    event.set_extra("_ffa_xhs_card_prefetch", (runtime, message, admission, ("/xhs", "comments", recent, "3")))
                    return PreparedChat(words, media, author_allowed, None, False)

    request = explicit_publication_revision(message.text)
    publication_followup = None
    image_source = "current"
    content_source = "none"
    prepared_publication_quote = False
    publication_photo_candidate = None

    if private and admission.role == Role.OWNER:
        if message.conversation.provider.platform in {"qq", "lark"}:
            self._desktop_bili_owner_message = replace(message, text="", media=())
        from fat_fish.gateway.bili_search_intent import classify_new_bili_search, is_new_bili_search_candidate

        actor = (admission.principal_id, message.sender.storage_key)
        candidate = publication_candidate(message.text) and not event.get_extra("_ffa_material")
        if message.reply_to and media is not None and (candidate or pending) and not message.text.lstrip().startswith("/"):
            from fat_fish.gateway.publication_image import native_publication_images

            event.set_extra("_ffa_publication_current_images", native_publication_images(event))
            try:
                await media(event, message, allowed, author_allowed)
                prepared_publication_quote = True
            except (UnsupportedMedia, OSError, LookupError):
                prepared_publication_quote = False
            except (ValueError, PermissionError):
                event.stop_event()
                return None
        if request is None:
            publication_followup = await self._publication_followup(slot, message, event, actor, pending, allowed)
        if publication_followup is None and candidate and request is None:
            chat, receipts, quote_material = await self._publication_intent_context(slot, message, event, actor)
            if await asyncio.to_thread(allowed):
                publication_followup = await classify_natural_publication(
                    self.context, event.unified_msg_origin, message.text.strip(), chat=chat, receipts=receipts,
                    quote=quote_material, images=len(message.media),
                    recent_images=await asyncio.to_thread(self._recent_publication_images.count,
                                                          (actor, message.conversation.storage_key)),
                )
                if self.pending.peek(actor, message.conversation.storage_key) != pending:
                    publication_followup = "changed"
        if isinstance(publication_followup, PublicationIntent):
            decision = publication_followup
            publication_followup = decision.action
            image_source, content_source = decision.images, decision.source
        if publication_followup == "chat":
            publication_followup = None
        if publication_followup in {"confirm", "cancel"}:
            request = None
            words = ["/" + publication_followup]
            event.set_extra("_ffa_confirmation_captured", True)
            event.set_extra("_ffa_confirmation_at_arrival", pending)
            event.set_extra("_ffa_reply_is_command", True)
        elif publication_followup in {"draft", "edit"}:
            action = publication_followup
            if action == "draft" and not bili_publication_context(message.text):
                action = "draft_platform_context"
            request = (action, message.text.strip())
        elif publication_followup in {"clarify", "changed", "unverified_quote"}:
            event.stop_event()
            event.set_extra("_ffa_reply_is_command", True)
            if pending and pending[1] == "bili-dynamic-revision":
                clarification = "你是要删除刚才预览中的动态吗？也可以发送 /cancel 取消。"
            elif pending and pending[1] in {"bili-dynamic", "bili-dynamic-preparing"}:
                clarification = "你是要直接发布刚才这版，还是要改稿？也可以发送 /cancel 取消。"
            else:
                clarification = "你是想起草一条 B 站动态吗？如果要配图，请说明用哪张，或直接引用图片。"
            receipt = {
                "clarify": clarification,
                "changed": "预览已变化或过期，请重新发起该操作。",
                "unverified_quote": "这条引用无法核对为当前预览。请在原私聊查看当前预览，再决定如何处理。",
            }[publication_followup]
            if await asyncio.to_thread(allowed):
                await self._send_command_receipt(event, None, receipt)
            return None
        editable = self._editable_bili_word_previews.get((actor, message.conversation.storage_key))
        if editable and editable[0] > time.monotonic() and not message.reply_to:
            from fat_fish.gateway.publication_attachment import is_returned_word_preview

            if is_returned_word_preview(event.get_messages(), message.text,
                                        projects_filename=message.conversation.provider.platform == "lark"):
                words = ["/bili", "publish", "import"]

        if publication_followup is None and request is None:
            expected = await self._natural_bili_page(runtime, message, admission.principal_id, event)
            if expected is not None:
                event.set_extra("_ffa_bili_expected_page", expected)
                event.set_extra("_ffa_reply_is_command", True)
                words = ["/bili", "results", "next"]
            elif (not message.media and not message.reply_to
                  and is_new_bili_search_candidate(message.text.strip())
                  and await asyncio.to_thread(allowed)):
                chat = await self._bili_search_intent_chat(slot, message, event)
                if query := await classify_new_bili_search(
                        self.context, event.unified_msg_origin, message.text.strip(), chat=chat,
                ):
                    words = ["/bili", "search", query]

    if (private and admission.role == Role.OWNER and message.conversation.provider.platform in {"qq", "lark"}
            and message.media and all(part.kind == "image" for part in message.media)
            and not event.get_extra("_ffa_material") and not message.reply_to
            and await asyncio.to_thread(allowed)):
        from fat_fish.gateway.publication_image import native_publication_images

        refs = native_publication_images(event)
        if len(refs) == len(message.media):
            actor = (admission.principal_id, message.sender.storage_key)
            photo_scope = (actor, message.conversation.storage_key)
            source_inputs = tuple(item.message for item in turn.items) if turn else (source_message,)
            platform = message.conversation.provider.platform
            source_guard = None
            if platform == "lark":
                visible = getattr(slot.provider, "publication_image_visible", None)
                native_chat = getattr(getattr(event.message_obj, "raw_message", None), "chat_id", None)
                source_id = message.message_id
                if callable(visible):
                    source_guard = lambda: visible(native_chat, source_id)
                else:
                    source_guard = lambda: False
                source_inputs = tuple(replace(item, media=()) for item in source_inputs)
            self._recent_publication_images.remember(photo_scope, message.event_id, refs, source_inputs,
                                                    platform=platform, source_allowed=source_guard)
            publication_photo_candidate = (photo_scope, refs, source_inputs)
            event.set_extra("_ffa_publication_photo_count", len(refs))
    if request is not None and private:
        event.stop_event()
        try:
            token = event.get_extra("_ffa_inbox_token")
            if token is not None:
                await asyncio.to_thread(self._onebot_inbox.mark_mutation, *token)
            if message.reply_to and media is not None and admission.role == Role.OWNER:
                from fat_fish.gateway.publication_image import native_publication_images

                if not prepared_publication_quote:
                    event.set_extra("_ffa_publication_current_images", native_publication_images(event))
                    await media(event, message, allowed, author_allowed)
                if await asyncio.to_thread(allowed):
                    self._remember_bili_quote(event, message, admission)
            if request[0] == "edit" and (not pending or pending[1] != "bili-dynamic"):
                receipt = "当前没有可修改的动态预览。请重新提出发布要求。"
            else:
                receipt = await self._natural_bili_publication(
                    runtime, message, admission, event, request, allowed, expected_pending=pending,
                    image_source=image_source, content_source=content_source,
                )
        except (OSError, PermissionError, sqlite3.Error, TypeError, ValueError) as exc:
            logger.warning("FFA publication preview unavailable (%s)", type(exc).__name__)
            receipt = "本次未能生成完整预览，未发送动态。"
        if receipt and await asyncio.to_thread(allowed):
            await self._send_command_receipt(event, None, receipt)
        return None
    return PreparedChat(words, media, author_allowed, publication_photo_candidate, prepared_publication_quote)
