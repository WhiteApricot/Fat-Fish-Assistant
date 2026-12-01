"""Apply a memory authorization check when the HTTP transport takes the body."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass


_active_guard = ContextVar("ffa_model_payload_guard", default=None)


@dataclass
class _PayloadGate:
    check: object
    error: BaseException | None = None

    def verify(self):
        if self.error is not None:
            raise self.error
        try:
            self.check()
        except BaseException as exc:
            self.error = exc
            raise


def payload_client(provider):
    sdk = getattr(provider, "client", None)
    client = getattr(sdk, "_client", None)
    hooks = getattr(client, "event_hooks", None)
    return client if isinstance(hooks, dict) and isinstance(hooks.get("request"), list) else None


async def _attach_guard(request):
    gate = _active_guard.get()
    if gate is None:
        return
    if request.method not in {"POST", "PUT", "PATCH"}:
        raise PermissionError("Protected memory requires a request body")
    if request.url.query:
        gate.verify()
    import httpx

    class CheckedBody(httpx.AsyncByteStream):
        def __init__(self, source):
            self.source = source

        async def __aiter__(self):
            # The HTTP client has acquired a connection by the time it requests
            # the payload. The JSON bytes have not left the request body stream.
            async for chunk in self.source:
                gate.verify()
                yield chunk

        async def aclose(self):
            await self.source.aclose()

    request.stream = CheckedBody(request.stream)


@contextmanager
def protect_model_payload(provider, check):
    if check is None:
        yield
        return
    client = payload_client(provider)
    if client is not None and _attach_guard not in client.event_hooks["request"]:
        client.event_hooks["request"].append(_attach_guard)
    gate = _PayloadGate(check)
    token = _active_guard.set(gate)
    try:
        gate.verify()
        yield
        if gate.error is not None:
            raise gate.error
    except Exception:
        if gate.error is not None:
            raise gate.error from None
        raise
    finally:
        _active_guard.reset(token)
