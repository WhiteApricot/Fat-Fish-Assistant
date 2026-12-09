"""Read an explicit Lark quote through the authenticated native SDK."""
import asyncio
import json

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


async def quote_context(event, message, author_allowed, allowed=lambda: True):
    from lark_oapi.api.im.v1 import ListMessageRequest

    event.set_extra("_ffa_publication_quote", None)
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
    if parent.sender.id == message.sender.subject and own_quote and excerpt(own_quote):
        event.set_extra("_ffa_verified_own_quote", own_quote[:2500])
    if event.is_private_chat() and own_quote and excerpt(own_quote):
        event.set_extra("_ffa_publication_quote", PublicationQuote(
            message.reply_to, own_quote[:1200], (), lambda: allowed() and author_allowed(parent.sender.id),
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
