"""Classify a follow-up after Core verifies its conversational scope."""

import asyncio
import json
import re


async def classify_scoped_intent(context, origin, *, data, guidance, choices=(), parse=None):
    if context is None or not origin:
        return None
    try:
        async with asyncio.timeout(4):
            provider = await context.get_using_provider_async(origin)
            if provider is None:
                return None
            result = await provider.text_chat(
                prompt=json.dumps(data, ensure_ascii=False),
                system_prompt=guidance,
                contexts=[],
                func_tool=None,
                request_max_retries=1,
            )
    except Exception:
        return None
    answer = getattr(result, "completion_text", None)
    if parse is not None and isinstance(answer, str) and len(answer) <= 1500:
        fenced = re.fullmatch(r"```(?:json)?\s+(.*?)\s*```", answer.strip(), re.IGNORECASE | re.DOTALL)
        try:
            return parse(json.loads(fenced[1] if fenced else answer))
        except (TypeError, ValueError):
            return None
    if isinstance(answer, str) and (choice := answer.strip().casefold()) in choices:
        return choice
    return None
