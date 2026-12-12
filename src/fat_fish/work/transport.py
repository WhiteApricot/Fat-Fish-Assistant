"""Authenticated, single-device Work listener."""
import asyncio
from dataclasses import dataclass
import hashlib
import hmac
from uuid import uuid4

from aiohttp import WSMsgType, web

from .protocol import CAPABILITIES, CHUNK_LIMIT, PATH, decode, encode, frame


@dataclass
class Link:
    socket: object
    worker_id: str
    connection_id: str
    capabilities: frozenset
    credential_hash: str

    async def send(self, kind, **fields):
        await self.socket.send_str(encode(frame(kind, connection_id=self.connection_id, **fields)))


class WorkTransport:
    def __init__(self, worker_id, token_hash, receive, connect, disconnect, *, revoked=None,
                 current_credential=None):
        self.worker_id = worker_id
        self.token_hash = token_hash
        self.receive = receive
        self.connect = connect
        self.disconnect = disconnect
        self.revoked = revoked
        self.current_credential = current_credential
        self.link = None
        self.runner = None
        self._connecting = asyncio.Lock()

    async def submission_link(self):
        # Complete the reconnect scan before creating tasks on this connection.
        async with self._connecting:
            return self.link

    async def start(self, port, tls):
        app = web.Application(client_max_size=65536)
        app.router.add_get(PATH, self._websocket)
        self.runner = web.AppRunner(app, access_log=None, shutdown_timeout=2)
        try:
            await self.runner.setup()
            site = web.TCPSite(self.runner, "127.0.0.1", port, ssl_context=tls)
            await site.start()
            return self.runner.addresses[0][1]
        except BaseException:
            await self.close()
            raise

    async def close(self):
        if self.link is not None:
            await self.link.socket.close()
        if self.runner is not None:
            await self.runner.cleanup()
            self.runner = None

    def credential(self):
        return self.current_credential() if self.current_credential else self.token_hash

    def authorized(self, link):
        return link.credential_hash == self.credential()

    async def _websocket(self, request):
        if self.revoked is not None and self.revoked():
            raise web.HTTPUnauthorized()
        scheme, _, key = request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "bearer":
            raise web.HTTPUnauthorized()
        expected = self.credential()
        if (expected is None or not key or len(key) > 256 or not hmac.compare_digest(
                hashlib.sha256(key.encode()).hexdigest(), expected)):
            raise web.HTTPUnauthorized()
        if self.link is not None and self.link.credential_hash != expected:
            raise web.HTTPServiceUnavailable()
        socket = web.WebSocketResponse(heartbeat=10, max_msg_size=25 + CHUNK_LIMIT, compress=False)
        await socket.prepare(request)
        link = None
        try:
            start = await socket.receive(timeout=5)
            if start.type != WSMsgType.TEXT:
                raise ValueError("Expected Work hello")
            hello = decode(start.data)
            caps = hello.get("capabilities")
            if (hello["type"] != "hello" or hello.get("worker_id") != self.worker_id
                    or not isinstance(caps, list) or len(caps) > 128
                    or not all(isinstance(x, str) and len(x) < 65 for x in caps)):
                raise ValueError("Invalid worker identity")
            async with self._connecting:
                if self.credential() != expected or (self.link is not None and self.link.credential_hash != expected):
                    raise ValueError("Work credential changed during handshake")
                link = Link(socket, self.worker_id, str(uuid4()), frozenset(caps) & CAPABILITIES, expected)
                await link.send("hello.ok", worker_id=link.worker_id, reply_to=hello["message_id"])
                previous, self.link = self.link, link
                if previous is not None:
                    await previous.socket.close(code=1000)
                await self.connect(link)
            async for msg in socket:
                if link is not self.link:
                    break
                if not self.authorized(link):
                    continue
                if msg.type == WSMsgType.TEXT:
                    payload = decode(msg.data)
                    if payload.get("connection_id") != link.connection_id:
                        raise ValueError("Stale connection")
                    if payload["type"] == "capabilities.changed":
                        caps = payload.get("capabilities")
                        if not isinstance(caps, list) or not all(isinstance(x, str) for x in caps):
                            raise ValueError("Invalid capabilities")
                        link.capabilities = frozenset(caps) & CAPABILITIES
                    elif payload["type"] == "heartbeat":
                        if not payload.get("reply_to"):
                            await link.send("heartbeat", reply_to=payload["message_id"])
                    else:
                        await self.receive(link, payload)
                elif msg.type == WSMsgType.BINARY:
                    await self.receive(link, msg.data)
                else:
                    break
        except (ValueError, TypeError, OSError, asyncio.TimeoutError):
            await socket.close(code=1008, message=b"invalid Work session")
        finally:
            if link is not None and self.link is link:
                self.link = None
                await self.disconnect(link)
        return socket
