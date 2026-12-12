"""Human-facing task references. Storage and transport always use UUIDs."""
import asyncio
import re

from .protocol import uuid_text


class TaskNumberError(ValueError):
    pass


def short_id(task_id):
    return task_id[:8]


def task_number(value):
    value = value.lower()
    if re.fullmatch("[0-9a-f]{8,32}", value):
        return value
    try:
        return uuid_text(value)
    except ValueError:
        raise TaskNumberError("请从 /work tasks 复制任务短号，例如 123e4567。") from None


def choose_number(matches):
    if not matches:
        raise TaskNumberError("当前会话没有匹配的任务，请用 /work tasks 核对短号。")
    if len(matches) == 1:
        return matches[0]
    codes = [ident.replace("-", "") for ident in matches]
    size = next(n for n in range(9, 33) if len({code[:n] for code in codes}) == len(codes))
    raise TaskNumberError("短号匹配多个任务，无法唯一确定。请用 /work show 核对后选用以下编号：" + "、".join(code[:size] for code in codes))


async def resolve_number(store, requester, value):
    number = task_number(value)
    if "-" in number:
        return number
    rows = await asyncio.to_thread(store.list_for, requester, prefix=number)
    return choose_number([row["id"] for row in rows])
