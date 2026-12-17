"""Read an explicit Lark quote through the authenticated native SDK."""
import asyncio
import base64
import json
import re

from fat_fish.gateway.quote_context import PublicationQuote, QUOTE_DEPTH, excerpt, with_neighbors
from fat_fish.adapters.lark_forwards import get_items, read_forward


def _label(row, bot):
    return "机器人" if row.sender.sender_type == "app" or row.sender.id == bot else "用户"


def _text(row):
    try:
        content = json.loads(row.body.content)
    except (AttributeError, TypeError, ValueError):
        return ""
    if not isinstance(content, dict):
        return ""
    if isinstance(content.get("text"), str):
        return content["text"]
    if row.msg_type == "post":
        return "\n".join("".join(part.get("text", "") for part in line if isinstance(part, dict))
                         for line in content.get("content", ()) if isinstance(line, list))
    return ""


async def _publication_images(event, parent, allowed):
    from lark_oapi.api.im.v1 import GetMessageResourceRequest

    from fat_fish.external_platform.image_publication import MAX_PUBLICATION_IMAGES
    from fat_fish.gateway.publication_image import _INPUT_LIMIT

    try:
        body = json.loads(parent.body.content)
        if parent.msg_type == "image":
            keys = [body.get("image_key")]
        elif parent.msg_type == "post":
            keys = [part.get("image_key") for line in body.get("content", ()) if isinstance(line, list)
                    for part in line if isinstance(part, dict) and part.get("tag") == "img"]
        else:
            return ()
        if (not 1 <= len(keys) <= MAX_PUBLICATION_IMAGES or not re.fullmatch(r"om_[A-Za-z0-9_-]+", parent.message_id)
                or any(not isinstance(key, str) or not re.fullmatch(r"img_[A-Za-z0-9_-]{1,120}", key) for key in keys)):
            return ()
        api = event.bot.im.v1.message_resource
        images = []
        async with asyncio.timeout(5):
            for key in keys:
                if not await asyncio.to_thread(allowed):
                    return ()
                request = (GetMessageResourceRequest.builder().message_id(parent.message_id)
                           .file_key(key).type("image").build())
                result = await api.aget(request)
                if not result.success() or result.file is None:
                    return ()
                raw = result.file.read(_INPUT_LIMIT + 1)
                if not isinstance(raw, bytes) or not 1 <= len(raw) <= _INPUT_LIMIT:
                    return ()
                images.append("base64://" + base64.b64encode(raw).decode("ascii"))
        return tuple(images) if await asyncio.to_thread(allowed) else ()
    except (AttributeError, OSError, RuntimeError, TimeoutError, TypeError, ValueError):
        return ()


async def quote_context(event, message, author_allowed, allowed=lambda: True, *, image_visible=None):
    from lark_oapi.api.im.v1 import ListMessageRequest

    event.set_extra("_ffa_publication_quote", None)
    event.set_extra("_ffa_verified_text_quote", None)
    chat = getattr(event.message_obj.raw_message, "chat_id", None)
    if not isinstance(chat, str) or not chat.startswith("oc_"):
        return ""
    try:
        api = event.bot.im.v1.message
    except AttributeError:
        return ""

    def verified(rows, ident):
        return next((row for row in rows if row.message_id == ident and row.chat_id == chat and row.sender
                     and getattr(row, "deleted", False) is not True
                     and row.sender.id and author_allowed(row.sender.id)), None)

    async def fetch(ident, timeout):
        return verified(await get_items(api, ident, timeout), ident)

    rows = await get_items(api, message.reply_to, 3)
    parent = verified(rows, message.reply_to)
    if parent is None:
        return ""
    if parent.msg_type == "merge_forward":
        event.set_extra("_ffa_material", True)
        return await read_forward(event, quoted=True, author_allowed=author_allowed, allowed=allowed, items=rows)
    native = next((part for part in event.get_messages()
                   if type(part).__name__ == "Reply" and str(part.id) == message.reply_to), None)
    content = _text(parent) or getattr(native, "message_str", "") or "[非文字消息]"
    quote = excerpt(content)
    if not quote:
        return ""
    own_quote = _text(parent)
    def quote_allowed():
        return (allowed() and author_allowed(parent.sender.id)
                and (image_visible is None or image_visible(chat, parent.message_id)))

    if parent.msg_type == "text" and own_quote and excerpt(own_quote):
        event.set_extra("_ffa_verified_text_quote", (message.reply_to, quote_allowed))
    images = ()
    if (event.is_private_chat() and parent.sender.id == message.sender.subject
            and event.get_extra("_ffa_publication_current_images") is not None):
        images = await _publication_images(event, parent, quote_allowed)
    if parent.sender.id == message.sender.subject and own_quote and excerpt(own_quote):
        event.set_extra("_ffa_verified_own_quote", own_quote[:2500])
    if event.is_private_chat() and (images or own_quote and excerpt(own_quote)):
        event.set_extra("_ffa_publication_quote", PublicationQuote(
            message.reply_to, own_quote[:1200], images, quote_allowed,
        ))
    bot = message.conversation.bot

    async def ancestors():
        seen = {message.message_id, message.reply_to}
        rows = []
        ident = getattr(parent, "parent_id", None)
        try:
            async with asyncio.timeout(4):
                while ident and len(rows) < QUOTE_DEPTH - 1 and ident not in seen:
                    row = await fetch(ident, 2)
                    if row is None:
                        break
                    text = excerpt(_text(row) or "[非文字消息]", 600)
                    if not text:
                        break
                    seen.add(ident)
                    rows.append(f"<message>{_label(row, bot)}：{text}</message>")
                    ident = getattr(row, "parent_id", None)
        except TimeoutError:
            pass
        return list(reversed(rows)), seen, bool(ident)

    async def adjacent(start, end, order):
        if start >= end:
            return []
        request = (ListMessageRequest.builder().container_id_type("chat").container_id(chat)
                   .start_time(str(start)).end_time(str(end)).sort_type(order).page_size(24).build())
        try:
            response = await asyncio.wait_for(api.alist(request), 2)
            if response.success() and response.data:
                return [row for row in response.data.items or () if row.chat_id == chat and row.sender
                        and getattr(row, "deleted", False) is not True
                        and row.sender.id and author_allowed(row.sender.id)]
        except (OSError, RuntimeError, ValueError, AttributeError, TimeoutError):
            pass
        return []

    try:
        anchor = int(parent.create_time)
    except (ValueError, TypeError):
        chain, _, truncated = await ancestors()
        return with_neighbors(f"{_label(parent, bot)}：{quote}", (), (), ancestry=chain, incomplete=truncated)
    second = anchor // 1000
    earlier, later, (chain, seen, truncated) = await asyncio.gather(
        adjacent(max(0, second - 1800), second + 1, "ByCreateTimeDesc"),
        adjacent(second, min(second + 1800, int(message.timestamp) + 1), "ByCreateTimeAsc"),
        ancestors(),
    )
    before, after = {}, {}
    for row in (*earlier, *later):
        if row.message_id in seen:
            continue
        try:
            stamp = int(row.create_time)
        except (ValueError, TypeError):
            continue
        if stamp == anchor or stamp > int(message.timestamp * 1000):
            continue
        body = _text(row)
        if body:
            (before if stamp < anchor else after)[row.message_id] = (
                stamp, _label(row, bot), body)
    return with_neighbors(f"{_label(parent, bot)}：{quote}", [row[1:] for row in sorted(before.values())],
                          [row[1:] for row in sorted(after.values())], ancestry=chain, incomplete=truncated)
