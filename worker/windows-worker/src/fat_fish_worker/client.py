"""Outbound Worker connection to its configured, authenticated FFA instance."""

import asyncio
from datetime import datetime, timezone
import ipaddress
import json
import logging
import sqlite3
import ssl
from urllib.parse import urlsplit
from uuid import UUID, uuid4, uuid5

import aiohttp

from . import features
from .artifacts import BLOCK, binary_frame
from .policy import WorkError

MAX_CONTROL = 64 * 1024
logger = logging.getLogger(__name__)


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise WorkError("invalid_argument", "duplicate JSON property")
    return result


def reject_constant(_):
    raise WorkError("invalid_argument", "non-finite JSON number")


class Client:
    def __init__(self, runtime, token):
        self.runtime, self.token = runtime, token
        self.config = runtime.config

    async def run(self):
        url = self.config["url"]
        parts = urlsplit(url)
        if parts.path != "/work/v1/connect" or not ipaddress.ip_address(parts.hostname).is_loopback:
            raise WorkError("invalid_configuration", "Use a local endpoint or an authenticated tunnel")
        testing = self.config.get("test_mode") is True
        if parts.scheme != "wss" and not (testing and parts.scheme == "ws"):
            raise WorkError("invalid_configuration", "TLS is required")
        context = None if parts.scheme == "ws" else ssl.create_default_context(cafile=self.config["certificate"])
        watch = asyncio.create_task(self.runtime.watch())
        connect = asyncio.create_task(self._serve(url, context))
        try:
            done, _ = await asyncio.wait((watch, connect), return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            watch.cancel()
            connect.cancel()
            await asyncio.gather(watch, connect, return_exceptions=True)
            await self.runtime.close()

    async def _serve(self, url, context):
        async with aiohttp.ClientSession(trust_env=False) as session:
            delay = .5
            while True:
                try:
                    async with session.ws_connect(
                        url, ssl=context, headers={"Authorization": f"Bearer {self.token}"},
                        max_msg_size=BLOCK + 25, heartbeat=10,
                    ) as socket:
                        delay = .5
                        await self.connected(socket)
                except (aiohttp.ClientError, TimeoutError, OSError, WorkError, ValueError):
                    pass
                await asyncio.sleep(delay)
                delay = min(delay * 2, 10)

    async def connected(self, socket):
        connection_id = None
        transfers = {}
        jobs = set()

        async def send(name, **fields):
            packet = dict(version=1, type=name, message_id=str(uuid4()), **fields)
            if connection_id is not None:
                packet["connection_id"] = connection_id
            data = json.dumps(packet, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            if len(data.encode()) > MAX_CONTROL:
                raise WorkError("message_too_large")
            await socket.send_str(data)

        async def receive_text(message):
            if len(message.data.encode()) > MAX_CONTROL:
                raise WorkError("message_too_large")
            packet = json.loads(message.data, object_pairs_hook=unique_object, parse_constant=reject_constant)
            if (not isinstance(packet, dict) or type(packet.get("version")) is not int
                    or packet["version"] != 1 or not isinstance(packet.get("type"), str)):
                raise WorkError("version_unsupported")
            if str(UUID(packet["message_id"])) != packet["message_id"]:
                raise WorkError("invalid_argument")
            return packet

        async def deliver(task, artifact):
            transfer = str(uuid5(UUID(task), artifact["artifact_id"]))
            if transfer in transfers:
                return
            queue = transfers[transfer] = asyncio.Queue(64)
            metadata = dict(task_id=task, transfer_id=transfer, **artifact)
            artifacts = self.runtime.artifacts

            async def next_ack():
                receipt = await asyncio.wait_for(queue.get(), 30)
                if (any(receipt.get(key) != metadata[key] for key in ("task_id", "transfer_id", "artifact_id"))
                        or receipt.get("state") not in {"receiving", "ready"}
                        or type(receipt.get("offset")) is not int
                        or not 0 <= receipt["offset"] <= artifact["size"]):
                    raise WorkError("invalid_artifact_receipt")
                return receipt

            try:
                identity = await self.runtime._thread(artifacts.inspect_outgoing, artifact)
                await send("artifact.offer", **metadata)
                ack = await next_ack()
                if ack["state"] != "ready":
                    offset = ack["offset"]
                    with artifacts.path(artifact["artifact_id"]).open("rb") as stream:
                        stream.seek(offset)
                        while data := stream.read(BLOCK):
                            if not self.runtime.connected:
                                return
                            await socket.send_bytes(binary_frame(transfer, offset, data))
                            offset += len(data)
                            if offset % (1024 * 1024) == 0 or offset == artifact["size"]:
                                while ack["offset"] < offset:
                                    ack = await next_ack()
                                    if ack["state"] != "receiving" or ack["offset"] > offset:
                                        raise WorkError("invalid_artifact_receipt")
                    await send("artifact.commit", task_id=task, transfer_id=transfer,
                               artifact_id=artifact["artifact_id"])
                    while ack["state"] != "ready":
                        ack = await next_ack()
                await self.runtime._thread(artifacts.confirm, task, artifact, ack, transfer, identity)
            except (OSError, TimeoutError, RuntimeError, WorkError, ValueError, KeyError, sqlite3.Error):
                return
            finally:
                transfers.pop(transfer, None)

        async def send_and_fetch(name, **fields):
            await send(name, **fields)
            result = fields.get("result")
            if name == "task.event" and fields.get("state") in {"succeeded", "failed"} and isinstance(result, dict):
                for key in ("artifact", "public_report"):
                    artifact = result.get(key)
                    if isinstance(artifact, dict):
                        job = asyncio.create_task(deliver(fields["task_id"], artifact))
                        jobs.add(job)
                        job.add_done_callback(jobs.discard)

        def active_task(task):
            context = self.runtime.contexts.get(task)
            return context if context and context.live() and context.action == "file.put" else None

        async def ack(entry):
            await send("artifact.ack", **{key: entry[key] for key in (
                "task_id", "transfer_id", "artifact_id", "offset", "state"
            )})

        def capabilities():
            return [*self.runtime.capabilities(), "task.query.result", "settings.sync"]

        advertised = capabilities()
        await send("hello", worker_id=self.config["worker_id"], capabilities=advertised)
        answer = await asyncio.wait_for(socket.receive(), 8)
        if answer.type != aiohttp.WSMsgType.TEXT:
            raise WorkError("invalid_handshake")
        hello = await receive_text(answer)
        if hello.get("type") != "hello.ok" or hello.get("worker_id") != self.config["worker_id"]:
            raise WorkError("invalid_handshake")
        connection_id = str(UUID(hello["connection_id"]))
        self.runtime.send = send_and_fetch
        self.runtime.connected = True
        negotiated = hello.get("capabilities")
        sync = isinstance(negotiated, list) and "settings.sync" in negotiated
        last_settings = None
        last_report = 0.0
        serial = asyncio.Lock()

        async def report(change=None):
            nonlocal advertised, last_settings, last_report
            async with serial:
                if change is None:
                    settings = await asyncio.to_thread(features.snapshot, self.config, self.runtime.state, remote=True)
                else:
                    if set(change) != {"version", "message_id", "connection_id", "type", "key", "enabled", "revision"}:
                        raise WorkError("invalid_argument")
                    settings = await asyncio.to_thread(
                        features.configure, self.config, self.runtime.state, change["key"], change["enabled"],
                        change["revision"], remote=True)
                    settings["reply_to"] = change["message_id"]
                now = asyncio.get_running_loop().time()
                if change is None and last_settings == settings["revision"] and (not sync or now - last_report < 45):
                    return
                latest = capabilities()
                if latest != advertised:
                    await send("capabilities.changed", capabilities=latest)
                    advertised = latest
                if sync:
                    await send("device.settings", **settings)
                    last_report = now
                last_settings = settings["revision"]

        async def observe():
            try:
                while True:
                    await asyncio.sleep(.75)
                    await report()
            except (ConnectionError, OSError, ValueError, sqlite3.Error, RuntimeError, WorkError):
                await socket.close()

        logger.info("已连接肥鱼助手。")
        try:
            if sync:
                await report()
            jobs.add(asyncio.create_task(observe()))
            async for message in socket:
                packet = {}
                try:
                    if message.type == aiohttp.WSMsgType.BINARY:
                        if len(message.data) < 24:
                            raise WorkError("invalid_argument")
                        transfer = str(UUID(bytes=message.data[:16]))
                        entry = self.runtime.artifacts.inbound.get(transfer)
                        if entry is None or active_task(entry["task_id"]) is None:
                            raise WorkError("permission_denied")
                        await ack(self.runtime.artifacts.chunk(message.data))
                        continue
                    if message.type != aiohttp.WSMsgType.TEXT:
                        break
                    packet = await receive_text(message)
                    if packet.get("connection_id") != connection_id:
                        raise WorkError("invalid_connection")
                    kind = packet.get("type")
                    task = packet.get("task_id")
                    if kind == "heartbeat" and not packet.get("reply_to"):
                        await send("heartbeat", reply_to=packet.get("message_id"))
                    elif kind == "device.configure" and sync:
                        await report(packet)
                    elif kind == "task.submit":
                        await self.runtime.submit(packet)
                    elif kind == "task.query":
                        await self.runtime.query(task, packet.get("after_seq", packet.get("after", 0)))
                        if packet.get("report_position") is True:
                            position = self.runtime.store.position(task)
                            await send("task.query.result", task_id=task, reply_to=packet["message_id"],
                                       found=position is not None,
                                       **(dict(state=position[0], seq=position[1]) if position else {}))
                    elif kind in {"task.cancel", "grant.revoke"}:
                        grant = packet.get("grant_id") if kind == "grant.revoke" else None
                        if kind == "grant.revoke" and not isinstance(grant, str):
                            raise WorkError("invalid_argument")
                        self.runtime.stop(task, grant_id=grant)
                        await send("task.control.ack", task_id=task, reply_to=packet.get("message_id"))
                    elif kind == "grant.renew":
                        self.runtime.renew(task, packet.get("lease_seconds"), packet.get("grant_id"),
                                           packet.get("policy_revision"))
                    elif kind in {"task.answer", "task.approval"}:
                        ctx = self.runtime.contexts.get(task)
                        if ctx is None:
                            raise WorkError("no_pending_request")
                        ctx.reply(packet)
                        await send("task.control.ack", task_id=task, reply_to=packet["message_id"])
                    elif kind == "artifact.offer":
                        ctx = active_task(task)
                        if ctx is None or ctx.params.get("artifact_id") != packet.get("artifact_id"):
                            raise WorkError("permission_denied")
                        await ack(self.runtime.artifacts.offer(packet))
                    elif kind == "artifact.commit":
                        if active_task(task) is None:
                            raise WorkError("permission_denied")
                        await ack(self.runtime.artifacts.commit(packet))
                        self.runtime.inbound.setdefault(task, asyncio.Event()).set()
                    elif kind == "artifact.ack":
                        queue = transfers.get(packet.get("transfer_id"))
                        if queue is not None and not queue.full():
                            queue.put_nowait(packet)
                    elif kind not in {"task.ack", "error", "heartbeat"}:
                        raise WorkError("unsupported_message")
                except (WorkError, KeyError, TypeError, ValueError) as exc:
                    kind = "task.rejected" if packet.get("type") == "task.submit" else "error"
                    await send(kind, task_id=packet.get("task_id"), reply_to=packet.get("message_id"),
                               code=exc.code if isinstance(exc, WorkError) else "invalid_argument")
        finally:
            self.runtime.connected = False
            self.runtime.send = None
            logger.info("与肥鱼助手的连接已断开。")
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
