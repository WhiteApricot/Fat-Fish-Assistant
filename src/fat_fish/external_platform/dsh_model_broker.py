"""Bound a Windows SDK model exchange to the trusted DeepSeek endpoint."""

import asyncio
import base64
import json
import re
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from fat_fish.external_platform.dsh_stdio import DshProtocolError


MODEL_API = "https://api.deepseek.com/anthropic/v1/messages"
MODELS = {"deepseek-flash", "deepseek-v4-flash"}
MAX_REQUEST = 128 * 1024
MAX_RESPONSE = 512 * 1024
MAX_CALLS = 4


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def _text(value):
    # Forward only text. SDK-specific block decorations and host-side tool calls
    # do not cross the network boundary.
    if isinstance(value, str):
        return value
    if (not isinstance(value, list) or not value or len(value) > 64
            or any(not isinstance(block, dict) or block.get("type") != "text"
                   or not isinstance(block.get("text"), str) for block in value)):
        raise ValueError("Unsupported model content")
    return [{"type": "text", "text": block["text"]} for block in value]


def model_payload(body):
    if not isinstance(body, str) or not 0 < len(body.encode()) <= MAX_REQUEST:
        raise ValueError("Model request exceeds budget")
    payload = json.loads(body)
    if (not isinstance(payload, dict) or payload.get("model") not in MODELS or payload.get("stream") is not True
            or payload.get("tools") not in (None, []) or not isinstance(payload.get("messages"), list)
            or not 1 <= len(payload["messages"]) <= 24):
        raise ValueError("Unsupported model request")
    messages = []
    for row in payload["messages"]:
        if not isinstance(row, dict) or row.get("role") not in ("user", "assistant"):
            raise ValueError("Unsupported model message")
        messages.append({"role": row["role"], "content": _text(row.get("content"))})
    result = {"model": payload["model"], "messages": messages, "stream": True, "max_tokens": 4096,
              "thinking": {"type": "disabled"}}
    if "system" in payload:
        result["system"] = _text(payload["system"])
    return json.dumps(result, ensure_ascii=False, allow_nan=False).encode()


def _request_model(encoded, key):
    request = Request(MODEL_API, data=encoded, headers={
        "Content-Type": "application/json", "x-api-key": key, "anthropic-version": "2023-06-01",
    })
    try:
        with build_opener(ProxyHandler({}), _NoRedirect()).open(request, timeout=18) as reply:
            if reply.status == 200 and reply.headers.get_content_type() == "text/event-stream":
                content = reply.read(MAX_RESPONSE + 1)
                if len(content) <= MAX_RESPONSE:
                    return 200, content
    except HTTPError as error:
        try:
            if 400 <= error.code <= 599:
                return error.code, b"{}"
        finally:
            error.close()
    return 502, b"{}"


class ModelBroker:
    def __init__(self, key, authorize, *, send=_request_model):
        self.key = key
        self.authorize = authorize
        self.send = send
        self.calls = 0

    async def __call__(self, frame):
        params = frame.get("params")
        if (frame.get("method") != "ffa/model" or not isinstance(frame.get("id"), str)
                or not re.fullmatch(r"ffa-model:[1-4]", frame["id"]) or not isinstance(params, dict)
                or set(params) != {"body"}):
            raise DshProtocolError("Unsupported Windows SDK reverse request")
        try:
            payload = model_payload(params["body"])
        except (UnicodeError, ValueError, TypeError):
            raise DshProtocolError("Unsupported Windows SDK model request") from None
        if (self.calls >= MAX_CALLS or frame["id"] != f"ffa-model:{self.calls + 1}"
                or not self.key or self.authorize is None or not await self.authorize()):
            raise PermissionError("Model relay is not authorized")
        self.calls += 1
        try:
            status, result = await asyncio.to_thread(self.send, payload, self.key)
        except (OSError, ValueError):
            status, result = 502, b"{}"
        if not await self.authorize():
            raise PermissionError("Model relay authorization changed")
        if not isinstance(result, bytes) or len(result) > MAX_RESPONSE or status not in {200, *range(400, 600)}:
            status, result = 502, b"{}"
        return {"status": status, "body": base64.b64encode(result).decode("ascii")}
