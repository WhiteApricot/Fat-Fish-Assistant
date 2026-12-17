"""Task admission, device reconciliation and event dispatch."""
import asyncio
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import re
import ssl
import sqlite3
import time
from weakref import WeakValueDictionary
from uuid import UUID, uuid5

from .artifacts import ARTIFACT_RETENTION_SECONDS, ArtifactReceiver, prune_completed
from .effects import interactive_popup
from .protocol import ACTIONS, CHUNK_LIMIT, TERMINAL, block, uuid_text
from .recovery import Reconciliation
from .security import TRUSTED_GROUP, authorize
from .store import WorkStore
from .transport import WorkTransport


logger = logging.getLogger(__name__)
PROGRESS_DELAY = 6.0


@dataclass
class ArtifactUpload:
    link: object
    task_id: str
    artifact_id: str
    size: int
    acks: asyncio.Queue
    job: asyncio.Task


class WorkService:
    def __init__(self, path, settings, *, recheck=None, event=None, progress=None, config_path=None,
                 outbound_receipt_id=None, progress_voice=None):
        self.path = path
        self.settings = settings
        self.config_path = config_path
        self.recheck = recheck
        self.event = event
        self.progress_event = progress
        self.progress_voice = progress_voice
        self.outbound_receipt_id = outbound_receipt_id
        self.observed_files = set()
        self.deferred_screens = set()
        self.progress_tasks = set()
        self.cancel_requests = {}
        self.store = WorkStore(path / "work.sqlite3")
        self.artifacts = ArtifactReceiver(path / "artifacts", self.store)
        self.transport = WorkTransport(settings["worker_id"], settings["token_sha256"],
                                       self.receive, self.connected, self.disconnected,
                                       revoked=self.device_revoked,
                                       current_credential=self.current_credential if config_path else None)
        self.lease_runner = None
        self.callbacks = set()
        self.delivery_locks = WeakValueDictionary()
        self.delivering = set()
        self.slots = asyncio.Semaphore(8)
        self.recovery = Reconciliation(self)
        self.uploads = {}
        self.upload_root = path / "uploads"
        self.upload_root.mkdir(exist_ok=True)

    @classmethod
    def configured(cls, private, **kwargs):
        filename = private / "ffa-work.json"
        if not filename.is_file():
            return None
        with filename.open(encoding="utf-8") as file:
            settings = json.load(file)
        if not isinstance(settings, dict):
            raise ValueError("Invalid Work settings")
        if settings.get("enabled") is not True or (private / "work" / "revoked").exists():
            return None
        if (type(settings.get("port")) is not int or not 1024 <= settings["port"] <= 65535
                or not isinstance(settings.get("worker_id"), str)
                or not re.fullmatch("[0-9A-Za-z._-]{1,80}", settings["worker_id"])
                or not isinstance(settings.get("token_sha256"), str)
                or not re.fullmatch("[0-9a-f]{64}", settings["token_sha256"])):
            raise ValueError("Invalid Work listener, identity or credential")
        return cls(private / "work", settings, config_path=filename, **kwargs)

    def device_revoked(self):
        return (self.path / "revoked").exists()

    def current_credential(self):
        try:
            current = json.loads(self.config_path.read_text(encoding="utf-8"))
            digest = current.get("token_sha256")
            if (current.get("enabled") is True and not self.device_revoked() and
                    all(current.get(key) == self.settings[key] for key in ("worker_id", "port")) and
                    isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest)):
                return digest
        except (OSError, ValueError, AttributeError):
            pass
        return None

    async def start(self):
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        tls.load_cert_chain(self.path / "certificate.pem", self.path / "private-key.pem")
        value = await self.transport.start(self.settings["port"], tls)
        self.lease_runner = asyncio.create_task(self._leases())
        self._schedule(self._cleanup())
        if self.event:
            self._schedule(self._drain())
        return value

    def task_lock(self, task):
        return self.delivery_locks.setdefault(task, asyncio.Lock())

    async def close(self):
        if self.lease_runner is not None:
            self.lease_runner.cancel()
            await asyncio.gather(self.lease_runner, return_exceptions=True)
            self.lease_runner = None
        await self.transport.close()
        if self.callbacks:
            for task in self.callbacks:
                task.cancel()
            await asyncio.gather(*self.callbacks, return_exceptions=True)

    async def submit(self, requester, source, action, params, origin, *, policy_revision=0, upload=None):
        if action not in ACTIONS or upload is not None and action not in {"file.put", "file.stat"}:
            raise ValueError("Unknown Work action")
        args = authorize(requester, action, params)
        if action == "agent.run" and args.get("computer_use") and (origin.platform != "qq" or origin.kind != "private"):
            raise PermissionError("Computer Use requires the owner's QQ private chat")
        if action == "screen.capture" and requester.role == "owner" and origin.kind != "private":
            raise PermissionError("Owner screenshots require a private chat")
        if action == "effect.play":
            from .effects import check_enabled

            await asyncio.to_thread(check_enabled, self, args["effect"])
            if interactive_popup(args):
                if requester.role == TRUSTED_GROUP:
                    if (origin.kind != "group" or origin.platform != "qq" or not requester.trust_revision
                            or origin.trust_revision != requester.trust_revision):
                        raise PermissionError("Interactive popup requires its initiating trusted group")
                    args["title"] = "【选择将发回QQ群】" + args.get("title", "来自群友的消息")[:69]
                elif origin.kind != "private" or origin.platform not in {"qq", "lark"}:
                    raise PermissionError("Interactive popup requires its initiating private chat")
        link = await self.transport.submission_link()
        if link is None or self.device_revoked() or (self.config_path and not self.transport.authorized(link)):
            raise ConnectionError("Worker offline")
        if action not in link.capabilities:
            raise NotImplementedError("Worker capability unavailable")
        row, fresh = await asyncio.to_thread(self.store.create, source, requester, link.worker_id,
                                            action, args, asdict(origin))
        if fresh:
            if requester.role == TRUSTED_GROUP:
                policy_revision = await self._revision(row)
                if policy_revision is None or self.recheck is None or link is not self.transport.link:
                    await asyncio.to_thread(self.store.receipt, row["id"], row["worker_id"],
                                            False, "permission_denied")
                    raise PermissionError("Work group authorization changed")
            if upload is not None:
                await asyncio.to_thread(self.store.put_artifact, row["id"], upload["artifact_id"], upload)
            timeout = {"agent.run": 3600, "script.run": 1800, "screen.capture": 10,
                       "file.get": 30, "file.stat": 30, "file.put": 1800, "workspace.apply": 60,
                       "project.lookup": 1800, "agent.models": 30}.get(action, 10)
            if action == "screen.capture":
                from .screens import window_target

                if window_target(args.get("target")):
                    timeout = 330  # Up to five minutes for window selection, then capture and OCR.
            if action == "effect.play" and interactive_popup(args):
                timeout = args.get("seconds", 45) + 8
            deadline = datetime.now(timezone.utc) + timedelta(seconds=15 if action == "effect.play" else 30)
            self.schedule_progress(row)
            try:
                await link.send("task.submit", task_id=row["id"], action=row["action"], params=args,
                                authorization={"grant_id": row["grant_id"], "policy_revision": policy_revision,
                                               "lease_seconds": 120, "role": requester.worker_role},
                                limits={"timeout_seconds": timeout, "output_bytes": 8388608},
                                submit_by=deadline.isoformat().replace("+00:00", "Z"))
            except (OSError, RuntimeError):
                # A broken transport does not prove that the worker did not start.
                pass
            else:
                if upload is not None and action == "file.put":
                    self._schedule(self._upload(link, row, upload))
        elif upload is not None:
            Path(upload["path"]).unlink(missing_ok=True)
        return row

    async def owned(self, requester, task_id, *, history_only=False):
        row = await asyncio.to_thread(self.store.get, uuid_text(task_id))
        if row is None or any(row[key] != getattr(requester, key)
                              for key in ("principal", "account", "conversation", "role")):
            raise PermissionError("Task is outside actor's scope")
        # Archived Agent receipts may predate the current submission schema.
        # Only the original owner's read-only detail view may skip that schema.
        if not (history_only and requester.role == "owner" and row["action"] == "agent.run"):
            authorize(requester, row["action"], json.loads(row["params"]))
        return row

    async def control(self, requester, task_id, kind, **fields):
        row = await self.owned(requester, task_id)
        if requester.role != "owner" or await self._revision(row) is None:
            raise PermissionError("Work control is outside actor's scope")
        link = self.transport.link
        if (not link or link.worker_id != row["worker_id"] or
                (self.config_path and not self.transport.authorized(link))):
            raise ConnectionError("Worker offline")
        if kind not in {"task.cancel", "task.query", "task.approval", "task.answer"}:
            raise ValueError("Unknown Work control")
        if kind in {"task.approval", "task.answer"}:
            from .approvals import pending_request

            current = pending_request(row)
            wanted_state = "waiting_approval" if kind == "task.approval" else "waiting_input"
            if row["state"] != wanted_state or not current or current[0] != fields.get("request_id"):
                raise ValueError("Work response is no longer pending")
            if kind == "task.approval":
                if "preference" in fields:
                    from .approvals import project_preferences
                    if not fields.get("approved") or fields["preference"] not in project_preferences(row).values():
                        raise ValueError("Unexpected project preference")
                if fields.get("digest") != current[1] or type(fields.get("approved")) is not bool:
                    raise ValueError("Invalid Work approval")
            else:
                answer = fields.get("answer")
                if not isinstance(answer, str) or not 0 < len(answer.strip()) <= 2000 or "\x00" in answer:
                    raise ValueError("Invalid Work answer")
        if kind != "task.cancel":
            await link.send(kind, task_id=task_id, **fields)
            return
        if row["state"] in TERMINAL | {"rejected"} or task_id in self.cancel_requests:
            return
        requested_at = time.time()
        self.cancel_requests[task_id] = requested_at
        try:
            await link.send(kind, task_id=task_id, **fields)
        except BaseException:
            if self.cancel_requests.get(task_id) == requested_at:
                self.cancel_requests.pop(task_id)
            raise
        if self.cancel_requests.get(task_id) == requested_at:
            self.schedule_progress(row, cancelling_since=requested_at)

    async def _rows(self, query, worker_id, **options):
        pages = query(worker_id, pages=True, **options)
        while page := await asyncio.to_thread(next, pages, None):
            for row in page:
                yield row

    async def _leases(self):
        next_renewal = time.monotonic() + 30
        while True:
            await asyncio.sleep(1)
            revoked = self.device_revoked()
            link = self.transport.link
            if revoked or (self.config_path and link is not None and not self.transport.authorized(link)):
                if link is not None:
                    try:
                        async for row in self._rows(self.store.active_for, link.worker_id, include_unknown=False):
                            await link.send("grant.revoke", task_id=row["id"], grant_id=row["grant_id"])
                    except (OSError, RuntimeError):
                        pass
                    await link.socket.close()
                if revoked:
                    await self.transport.close()
                    return
                continue
            if time.monotonic() < next_renewal:
                continue
            next_renewal = time.monotonic() + 30
            link = self.transport.link
            if link is None:
                continue
            try:
                async for row in self._rows(self.store.active_for, link.worker_id, include_unknown=False):
                    revision = await self._revision(row)
                    if revision is None:
                        await link.send("grant.revoke", task_id=row["id"], grant_id=row["grant_id"])
                    else:
                        await link.send("grant.renew", task_id=row["id"], grant_id=row["grant_id"],
                                        lease_seconds=120, policy_revision=revision)
            except (OSError, RuntimeError):
                continue

    async def _revision(self, row):
        if self.device_revoked():
            return None
        return 0 if self.recheck is None else await self.recheck(row)

    async def refresh(self, row):
        link = self.transport.link
        if (not link or link.worker_id != row["worker_id"] or row["id"] in self.recovery.pending
                or await self._revision(row) is None):
            return
        await self.recovery.query(link, row)
        self.recovery.schedule(link)

    async def connected(self, link):
        self.recovery.pending.clear()
        async for row in self._rows(self.store.active_for, link.worker_id):
            revision = await self._revision(row)
            if revision is None:
                await link.send("grant.revoke", task_id=row["id"], grant_id=row["grant_id"])
            else:
                if row["state"] != "outcome_unknown":
                    self.schedule_progress(row)
                if row["action"] == "effect.play" and await asyncio.to_thread(self.store.popup_started, row["id"]):
                    self.notify(row["id"])
            await self.recovery.query(link, row)
            if (revision is not None and row["action"] == "file.put"
                    and "task.query.result" not in getattr(link, "capabilities", ())
                    and row["state"] not in {"pending_submit", "outcome_unknown"}):
                await self.resume_upload(link, row)
        self.recovery.schedule(link)
        async for row in self._rows(self.store.missing_artifacts, link.worker_id):
            if await self._revision(row) is not None:
                await link.send("task.query", task_id=row["id"], after_seq=row["seq"] - 1)

    async def disconnected(self, link):
        for upload in tuple(self.uploads.values()):
            if upload.link is link:
                upload.job.cancel()

    async def _artifact_ack(self, link, transfer_id, item, state, *, reply_to=None):
        to = {"reply_to": reply_to} if reply_to else {}
        await link.send("artifact.ack", task_id=item.task_id, transfer_id=transfer_id,
                        artifact_id=item.artifact_id, offset=item.offset, state=state, **to)

    def notify(self, task_id):
        if self.event is not None and task_id not in self.delivering:
            self.delivering.add(task_id)
            self._schedule(self._deliver_pending(task_id))

    async def _deliver_pending(self, task_id):
        try:
            async with self.slots:
                item = await asyncio.to_thread(self.store.pending_delivery, task_id)
                if not item or item["issue"] or item["due"] > time.time():
                    return
                try:
                    if self.device_revoked():
                        raise PermissionError
                    result = await self.event(task_id)
                    issue = result if result in ("retry", "uncertain", "failed", "revoked") else None
                except PermissionError:
                    issue = "revoked"
                except Exception as exc:
                    logger.warning("Work delivery deferred (%s)", type(exc).__name__)
                    issue = "retry"
                await asyncio.to_thread(self.store.settle_delivery, item, issue)
        finally:
            self.delivering.discard(task_id)

    async def _drain(self):
        while True:
            try:
                for task_id in await asyncio.to_thread(self.store.due_deliveries):
                    self.notify(task_id)
            except sqlite3.Error as exc:
                logger.warning("Work delivery scan deferred (%s)", type(exc).__name__)
            await asyncio.sleep(1)

    async def _cleanup(self):
        while True:
            try:
                cutoff = time.time() - ARTIFACT_RETENTION_SECONDS
                for item in await asyncio.to_thread(self.store.artifacts_due, cutoff):
                    async with self.task_lock(item[0]):
                        await asyncio.to_thread(prune_completed, self.store, self.artifacts.path,
                                                self.upload_root, cutoff, items=[item])
            except (OSError, sqlite3.Error) as exc:
                logger.warning("Work artifact cleanup deferred (%s)", type(exc).__name__)
            await asyncio.sleep(3600)

    def schedule_progress(self, row, *, cancelling_since=None):
        task_id = row["id"]
        key = task_id, cancelling_since is not None
        if self.progress_event is None or key in self.progress_tasks:
            return
        self.progress_tasks.add(key)
        started_at = row["created"] if cancelling_since is None else cancelling_since
        self._schedule(self._pending_progress(key, started_at + PROGRESS_DELAY))

    async def _pending_progress(self, key, deadline):
        from fat_fish.commands.progress import discard_voice, prepare_voice

        task_id, cancelling = key
        voice = None
        if factory := getattr(self, "progress_voice", None):
            voice = prepare_voice(lambda: factory(task_id, cancelling), remaining=deadline - time.time())
        try:
            await asyncio.sleep(max(0, deadline - time.time()))
            row = await asyncio.to_thread(self.store.get, task_id)
            if not row or row["state"] in TERMINAL:
                return
            if not cancelling and task_id in getattr(self, "observed_files", ()):
                return
            options = {"cancelling": True} if cancelling else {}
            if voice is not None:
                options["voice"] = voice
            await self.progress_event(task_id, **options)
        finally:
            discard_voice(voice)
            self.progress_tasks.discard(key)

    def _schedule(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.callbacks.add(task)
        task.add_done_callback(self._callback_done)

    async def resume_upload(self, link, row):
        item = await asyncio.to_thread(self.store.artifact, row["id"], json.loads(row["params"])["artifact_id"])
        if item:
            self._schedule(self._upload(link, row, item))

    async def _upload(self, link, row, item):
        task_id = row["id"]
        transfer = str(uuid5(UUID(task_id), item["artifact_id"]))
        if await self._revision(row) is None or link is not self.transport.link:
            return
        prior = self.uploads.get(transfer)
        if prior is not None:
            if prior.link is link:
                return
            prior.job.cancel()
        upload = ArtifactUpload(link, task_id, item["artifact_id"], item["size"], asyncio.Queue(32),
                                asyncio.current_task())
        self.uploads[transfer] = upload
        queue = upload.acks
        fields = {"task_id": task_id, "transfer_id": transfer, "artifact_id": item["artifact_id"]}
        try:
            await link.send("artifact.offer", **fields, **{key: item[key] for key in
                            ("filename", "sha256", "size", "content_type")})
            ack = await asyncio.wait_for(queue.get(), 30)
            offset = ack["offset"]
            if type(offset) is not int or not 0 <= offset <= item["size"] or ack["state"] == "ready":
                return
            with Path(item["path"]).open("rb") as source:
                source.seek(offset)
                while data := await asyncio.to_thread(source.read, CHUNK_LIMIT):
                    if await self._revision(row) is None or link is not self.transport.link:
                        return
                    await link.socket.send_bytes(UUID(transfer).bytes + offset.to_bytes(8, "big") + data)
                    offset += len(data)
                    while ack["offset"] < offset:
                        ack = await asyncio.wait_for(queue.get(), 30)
                        if ack["state"] != "receiving" or ack["offset"] > offset:
                            raise ValueError("Unexpected artifact upload acknowledgement")
            await link.send("artifact.commit", **fields)
            while (await asyncio.wait_for(queue.get(), 30))["state"] != "ready":
                pass
        finally:
            if self.uploads.get(transfer) is upload:
                self.uploads.pop(transfer)

    def _callback_done(self, task):
        self.callbacks.discard(task)
        if not task.cancelled():
            task.exception()

    async def receive(self, link, message):
        if isinstance(message, bytes):
            transfer, _, _ = block(message)
            item = self.artifacts.transfers.get(transfer)
            row = await asyncio.to_thread(self.store.get, item.task_id) if item else None
            if not row or row["worker_id"] != link.worker_id or await self._revision(row) is None:
                raise ValueError("Artifact permission revoked")
            ident, item = await asyncio.to_thread(self.artifacts.append, message)
            await self._artifact_ack(link, ident, item, "receiving")
            return
        kind = message["type"]
        if kind == "artifact.ack":
            upload = self.uploads.get(uuid_text(message.get("transfer_id")))
            if upload is None or upload.link is not link or link is not self.transport.link:
                return
            offset, state = message.get("offset"), message.get("state")
            if (message.get("task_id") != upload.task_id or message.get("artifact_id") != upload.artifact_id
                    or type(offset) is not int or not 0 <= offset <= upload.size
                    or state not in ("receiving", "ready") or state == "ready" and offset != upload.size):
                raise ValueError("Invalid artifact upload acknowledgement")
            if not upload.acks.full():
                upload.acks.put_nowait(message)
            return
        if kind in {"error", "grant.renewed", "grant.revoked", "task.control.ack"}:
            return
        task_id = uuid_text(message.get("task_id"))
        if kind == "task.query.result":
            if self.transport.link is link:
                await self.recovery.answer(link, message)
            return
        if kind in {"task.accepted", "task.rejected"}:
            await asyncio.to_thread(self.store.receipt, task_id, link.worker_id,
                                    kind == "task.accepted", message.get("code"))
            if kind == "task.rejected":
                self.cancel_requests.pop(task_id, None)
                self.notify(task_id)
        elif kind in {"task.event", "task.snapshot"}:
            seq = message.get("seq")
            state = message.get("state")
            detail = {key: message[key] for key in ("result", "code") if key in message}
            water, changed = await asyncio.to_thread(self.store.event, task_id, link.worker_id,
                                                     seq, state, detail, snapshot=kind == "task.snapshot")
            if changed and state in TERMINAL | {"outcome_unknown"}:
                self.cancel_requests.pop(task_id, None)
            # A dropped acknowledgement must not suppress a locally committed result.
            if changed and state in TERMINAL | {"outcome_unknown", "waiting_input", "waiting_approval"}:
                self.notify(task_id)
            if changed and state == "running" and isinstance(detail.get("result"), dict):
                result = detail["result"]
                if result.get("effect") == "popup" and result.get("disposition") == "started":
                    row = await asyncio.to_thread(self.store.get, task_id)
                    if row["action"] == "effect.play" and interactive_popup(json.loads(row["params"])):
                        self.notify(task_id)
            if type(seq) is int and seq > water:
                await link.send("task.query", task_id=task_id, after_seq=water)
            else:
                await link.send("task.ack", task_id=task_id, seq=water, reply_to=message["message_id"])
        elif kind in {"artifact.offer", "artifact.commit"}:
            row = await asyncio.to_thread(self.store.get, task_id)
            if not row or row["worker_id"] != link.worker_id or await self._revision(row) is None:
                raise ValueError("Artifact permission revoked")
            result = json.loads(row["result"] or "null")
            expected = result.get("artifact") if isinstance(result, dict) else None
            if row["state"] == "succeeded" and row["action"] == "agent.run" and isinstance(result, dict):
                from .context import public_agent_artifact

                report = public_agent_artifact(result)
                if report is not None and report.get("artifact_id") == message.get("artifact_id"):
                    expected = report
            failed_script = (row["state"] == "failed" and row["action"] in {"script.run", "project.lookup"}
                             and row["code"] == "script_failed" and isinstance(result, dict)
                             and type(result.get("returncode")) is int and result["returncode"] != 0)
            if ((row["state"] != "succeeded" and not failed_script) or not isinstance(expected, dict)
                    or expected.get("artifact_id") != message.get("artifact_id")):
                raise ValueError("Artifact is not attached to a completed task")
            if kind == "artifact.offer":
                if any(expected.get(field) != message.get(field)
                       for field in ("filename", "size", "sha256", "content_type")):
                    raise ValueError("Changed artifact metadata")
                recorded = await asyncio.to_thread(self.store.artifact, task_id, message.get("artifact_id"),
                                                   include_expired=True)
                if recorded and recorded.get("expired"):
                    await link.send("error", task_id=task_id, code="artifact_expired",
                                    reply_to=message["message_id"])
                    return
                item, state = await asyncio.to_thread(self.artifacts.offer, message)
            else:
                item = await asyncio.to_thread(self.artifacts.commit, message)
                state = "ready"
            if state == "ready":
                self.notify(task_id)
            await self._artifact_ack(link, message["transfer_id"], item, state, reply_to=message["message_id"])


@dataclass(frozen=True)
class Origin:
    platform: str
    instance: str
    bot: str
    peer: str
    thread: str
    kind: str = "private"
    sender: str | None = None
    trust_revision: str | None = None
    native_message_id: str | None = None
    native_chat_id: str | None = None
    natural: bool | None = None
    summary_segments: int | None = None
    session_source: str | None = None
    session_reason: str | None = None

    @classmethod
    def from_message(cls, message, *, trust_revision=None, native_quote=False, natural=None, summary_segments=None):
        room = message.conversation
        return cls(room.provider.platform, room.provider.instance, room.bot, room.peer, room.thread,
                   room.kind.value, message.sender.subject if room.kind.value == "group" else None,
                   trust_revision, cls.quote_message_id(message) if native_quote else None,
                   message.native_chat_id if native_quote else None, natural, summary_segments)

    @staticmethod
    def quote_message_id(message):
        room = message.conversation
        if room.provider.platform == "qq" and room.kind.value in {"private", "group"}:
            from fat_fish.adapters.onebot_retraction import signed_id

            return signed_id(message.message_id)
        if (room.provider.platform == "lark" and room.kind.value == "private" and message.native_chat_id
                and re.fullmatch(r"om_[A-Za-z0-9_-]{1,120}", message.message_id)):
            return message.message_id
