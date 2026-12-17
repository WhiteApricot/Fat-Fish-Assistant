"""Bound a Windows SDK model exchange to the trusted DeepSeek endpoint."""

import asyncio
from contextvars import ContextVar
import logging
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

# The SDK opens its broker in the current turn context. Never share a meter
# between tasks or accept limits from the plugin, prompt or provider.
market_turn = ContextVar("market_turn", default=None)


market_usage = ContextVar("market_usage", default=None)


class MarketLimit(RuntimeError):
    pass


class MarketTurn:
    def __init__(self, purpose):
        self.purpose = purpose
        self.limit, self.output = {
            "feedback": (18000, 768),
            "source-feedback": (64000, 4096),
            "adapter-draft": (64000, 4096),
        }.get(purpose, (8000, 768))
        self.sent = False
        self.error = None

    def check(self, size):
        # Conservative reservation for UTF-8 text, envelopes and output.
        if self.sent or size + 256 + self.output > self.limit:
            self.error = "已达本次插件分析预算，已停止请求。请缩小排查范围后再试。"
            raise MarketLimit(self.error)

    def prepare(self, payload):
        self.check(len(payload))
        body = json.loads(payload)
        body["max_tokens"] = self.output
        self.sent = True
        return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()

    def record(self, content):
        usage = {}
        for line in content.splitlines():
            if not line.startswith(b"data:"):
                continue
            try:
                event = json.loads(line[5:])
                for data in (event.get("message", {}).get("usage"), event.get("usage")):
                    if isinstance(data, dict):
                        for key in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
                            value = data.get(key)
                            if type(value) is int and value >= 0:
                                usage[key] = max(value, usage.get(key, 0))
            except (AttributeError, ValueError, RecursionError):
                continue
        collected = market_usage.get()
        if collected is not None:
            collected.append(usage)
        logging.getLogger(__name__).info("Market DSH %s usage=%s", self.purpose, usage or "unavailable")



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
        self.market = market_turn.get()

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
        if self.market is not None:
            payload = self.market.prepare(payload)
        self.calls += 1
        try:
            status, result = await asyncio.to_thread(self.send, payload, self.key)
        except (OSError, ValueError):
            status, result = 502, b"{}"
        if not await self.authorize():
            raise PermissionError("Model relay authorization changed")
        if not isinstance(result, bytes) or len(result) > MAX_RESPONSE or status not in {200, *range(400, 600)}:
            status, result = 502, b"{}"
        if self.market is not None and status == 200:
            self.market.record(result)
        return {"status": status, "body": base64.b64encode(result).decode("ascii")}
