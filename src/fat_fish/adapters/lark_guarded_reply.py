"""Guard the pinned Lark SDK's protected reply body at HTTP transport handoff."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import json
import re

from fat_fish.adapters.native_receipts import collect_receipts
from fat_fish.memory.reply_guard import Delivery


_reply_permit = ContextVar("ffa_lark_reply_permit", default=None)
_reply_receipts = ContextVar("ffa_lark_reply_receipts", default=None)
_REPLY_URI = "/open-apis/im/v1/messages/:message_id/reply"
_SEND_URIS = frozenset({_REPLY_URI, "/open-apis/im/v1/messages"})


def message_id(value):
    if isinstance(value, str) and re.fullmatch(r"om_[A-Za-z0-9_-]+", value):
        return value
    return None


@dataclass
class _RequestPermit:
    consume: object
    verdict: Delivery | None = None

    def accept(self):
        if self.verdict is not None:
            raise PermissionError("Protected Lark reply cannot be submitted twice")
        self.verdict = self.consume(lambda: True)
        if self.verdict is not Delivery.SUBMITTED:
            raise PermissionError("Lark reply authorization changed")


def record_lark_reply(receipt):
    receipts = _reply_receipts.get()
    if receipts is not None:
        receipts.record(receipt)


def _install():
    from lark_oapi.core.http import transport
    import httpx

    original = transport.Transport.aexecute
    if getattr(original, "_ffa_lark_permit", False):
        return

    async def guarded(conf, request, option=None):
        permit = _reply_permit.get()
        if permit is None or request.uri != _REPLY_URI:
            receipts = _reply_receipts.get()
            if (receipts is not None and receipts.transport is conf and request.uri in _SEND_URIS
                    and request.http_method.name == "POST"):
                try:
                    raw = await original(conf, request, option)
                except BaseException:
                    receipts.record(None)
                    raise
                receipt = None
                if 200 <= raw.status_code < 300:
                    try:
                        result = json.loads(raw.content)
                        data = result.get("data") if isinstance(result, dict) and result.get("code") == 0 else None
                        if isinstance(data, dict):
                            receipt = message_id(data.get("message_id"))
                    except (UnicodeError, ValueError):
                        pass
                receipts.record(receipt)
                return raw
            return await original(conf, request, option)
        if request.files or request.body is None:
            raise PermissionError("Protected Lark reply requires a plain JSON body")
        option = option or transport.RequestOption()
        url = transport._build_url(conf.domain, request.uri, request.paths)
        headers = transport._build_header(request, option, conf)
        body = json.loads(transport.JSON.marshal(request.body))

        class AcceptedBody(httpx.AsyncByteStream):
            def __init__(self, source):
                self.source = source

            async def __aiter__(self):
                async for chunk in self.source:
                    permit.accept()
                    yield chunk

            async def aclose(self):
                await self.source.aclose()

        async with httpx.AsyncClient() as client:
            outgoing = client.build_request(str(request.http_method.name), url, headers=headers,
                                            params=request.queries, json=body, timeout=conf.timeout)
            outgoing.stream = AcceptedBody(outgoing.stream)
            response = await client.send(outgoing, follow_redirects=False)
            result = transport.RawResponse()
            result.status_code = response.status_code
            result.headers = dict(response.headers)
            result.content = response.content
            return result

    guarded._ffa_lark_permit = True
    transport.Transport.aexecute = staticmethod(guarded)


def collect_lark_receipts(event):
    resource = getattr(getattr(getattr(getattr(event, "bot", None), "im", None), "v1", None), "message", None)
    configuration = getattr(resource, "config", None)
    if configuration is None:
        return None
    _install()
    return collect_receipts(_reply_receipts, configuration)


@contextmanager
def protected_lark_reply(consume):
    _install()
    permit = _RequestPermit(consume)
    token = _reply_permit.set(permit)
    try:
        yield permit
    finally:
        _reply_permit.reset(token)
