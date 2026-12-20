"""FFA ingress and outbound dispatch. Each registered connection owns its lifecycle."""
import asyncio
from pathlib import Path
from functools import partial
import logging
import json
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Protocol

from fat_fish.communication.model import (
    Account, AdapterManifest, Capability, ChatKind, Conversation, DeliveryRejected, NativeReplyReceipt,
    NotSubmitted, Outgoing, ProviderId, SINGLE_INSTANCE_PLATFORMS, identifier,
)
from fat_fish.communication.reply_outbox import ReplyOutbox
from fat_fish.core.identity import PlatformAccountAlreadyLinked, Role
from fat_fish.gateway.dedup import SeenMessages
from fat_fish.gateway.claim_checkpoint import ClaimLedgerBusy
from fat_fish.permissions.service import PermissionService


logger = logging.getLogger(__name__)
IDENTITY_VERIFIED = "账号验证已完成。"


class CommunicationProvider(Protocol):
    address: ProviderId
    bot: str
    capabilities: frozenset[Capability]

    async def start(self): ...
    async def stop(self): ...
    async def healthy(self) -> bool: ...
    async def send_checked(self, target: Conversation, message: Outgoing, allowed) -> NativeReplyReceipt | None: ...


@dataclass
class Connection:
    provider: CommunicationProvider
    manifest: AdapterManifest | None = None
    state: str = "disabled"
    enabled: bool = False
    start_attempts: int = 0
    last_error: str | None = None
    last_health_check: float | None = None
    last_healthy_at: float | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class CommunicationRuntime:
    def __init__(self, identities, dedup_path, *, on_delivery=None, on_retraction=None, on_context_delivery=None):
        self.identities = identities
        self.permissions = PermissionService(identities)
        self.mode_directory = Path(dedup_path).parent
        self.seen = SeenMessages(dedup_path)
        self.reply_outbox = ReplyOutbox(dedup_path)
        self._reply_recovery_lock = asyncio.Lock()
        self._replies_recovered = False
        self._active_native_replies = set()
        self.connections = {}
        self.identity_binding_routes = {}
        self.on_delivery = on_delivery
        self.on_retraction = on_retraction
        self.on_context_delivery = on_context_delivery
        self._inflight = set()
        self._claim_slots = asyncio.Semaphore(32)
        self._settlement_slots = asyncio.Semaphore(16)
        self._outbox_slots = asyncio.Semaphore(16)

    def register(self, provider):
        if provider.address in self.connections:
            raise ValueError("Provider already registered")
        manifest = getattr(provider, "manifest", None)
        if manifest is not None and (
                manifest.address != provider.address or manifest.capabilities != provider.capabilities):
            raise ValueError("Adapter manifest does not match its provider")
        if getattr(provider, "requires_native_access", False):
            self.identities.require_native_access(provider.address)
        self.connections[provider.address] = Connection(provider, manifest)

    async def enable(self, address):
        slot = self.connections[address]
        async with slot.lock:
            if slot.enabled:
                return True
            if slot.state == "stop_failed":
                return False
            if address.platform in SINGLE_INSTANCE_PLATFORMS and any(
                    other.platform == address.platform and other != address
                    and connection.state in {"starting", "running", "stop_failed"}
                    for other, connection in self.connections.items()):
                logger.warning("Another provider instance is active for platform %s", address.platform)
                return False
            slot.state = "starting"
            try:
                slot.start_attempts += 1
                await slot.provider.start()
            except (Exception, asyncio.CancelledError) as exc:
                slot.last_error = type(exc).__name__
                try:
                    await slot.provider.stop()
                except (Exception, asyncio.CancelledError) as cleanup_error:
                    slot.state = "stop_failed"
                    logger.warning("FFA provider startup cleanup failed (%s)", type(cleanup_error).__name__)
                    if isinstance(cleanup_error, asyncio.CancelledError):
                        raise
                else:
                    slot.state = "start_failed"
                if isinstance(exc, asyncio.CancelledError):
                    raise
                logger.warning("FFA provider start failed (%s)", type(exc).__name__)
                return False
            slot.enabled = True
            slot.state = "running"
            slot.last_error = None
            return True

    async def disable(self, address):
        slot = self.connections[address]
        slot.enabled = False
        async with slot.lock:
            if slot.state == "disabled":
                return
            slot.enabled = False
            try:
                await slot.provider.stop()
            except (Exception, asyncio.CancelledError) as exc:
                slot.state = "stop_failed"
                slot.last_error = type(exc).__name__
                logger.warning("FFA provider stop failed (%s)", type(exc).__name__)
                if isinstance(exc, asyncio.CancelledError):
                    raise
                return
            slot.state = "disabled"

    async def health(self, address):
        slot = self.connections[address]
        async with slot.lock:
            if slot.enabled:
                try:
                    healthy = await slot.provider.healthy()
                except Exception as exc:
                    healthy = False
                    slot.last_error = type(exc).__name__
                slot.last_health_check = time.time()
                if healthy:
                    slot.last_healthy_at = slot.last_health_check
                    slot.last_error = None
                slot.state = "running" if healthy else "unhealthy"
            return "unhealthy" if slot.state in {"start_failed", "stop_failed"} else slot.state

    async def health_snapshot(self, address):
        await self.health(address)
        slot = self.connections[address]
        return {
            "state": slot.state, "enabled": slot.enabled,
            "start_attempts": slot.start_attempts,
            "restart_attempts": max(0, slot.start_attempts - 1),
            "last_error": slot.last_error,
            "last_health_check": slot.last_health_check,
            "last_healthy_at": slot.last_healthy_at,
        }

    async def stop_all(self):
        await asyncio.gather(*(self.disable(address) for address in self.connections))
        return all(slot.state == "disabled" for slot in self.connections.values())

    def accepts(self, event):
        room = event.conversation
        slot = self.connections.get(room.provider)
        return bool(slot and slot.enabled and room.bot == slot.provider.bot and event.sender.subject != room.bot)

    async def verify_account(self, event):
        if not self.accepts(event):
            return None
        slot = self.connections[event.conversation.provider]
        if not getattr(slot.provider, "verification_capabilities", ()):
            return None
        async with slot.lock:
            if not self.accepts(event):
                return None
            try:
                account = await slot.provider.verify_account(event)
            except Exception as exc:
                slot.state = "unhealthy"
                logger.warning("FFA account verification failed (%s)", type(exc).__name__)
                return None
            return account if self.accepts(event) and account == event.sender else None

    def authorize(self, event):
        room = event.conversation
        if not self.accepts(event):
            return None
        return self.permissions.conversation(event.sender, room, mentions=event.mentions)

    def admit(self, event, *, group_context=False):
        if group_context and self.accepts(event) and event.conversation.kind is ChatKind.GROUP:
            permission = self.permissions.conversation(event.sender, event.conversation)
        else:
            permission = self.authorize(event)
        if permission and self.seen.begin_delivery("ingress", event.event_id):
            return permission
        return None

    async def admit_async(self, event, *, group_context=False):
        operation = self.admit
        if group_context:
            operation = partial(operation, group_context=True)
        claim = asyncio.create_task(self._ledger_retry(self._claim_slots, operation, event))
        try:
            return await asyncio.shield(claim)
        except asyncio.CancelledError:
            if await claim:
                await self.finish_receive_async(event, "retryable")
            raise

    async def _ledger_retry(self, slots, operation, *args, **kwargs):
        async with slots:
            delay = .05
            while True:
                try:
                    return await asyncio.to_thread(operation, *args, **kwargs)
                except sqlite3.OperationalError as exc:
                    code = getattr(exc, "sqlite_errorcode", 0)
                    if not isinstance(exc, ClaimLedgerBusy) and (code & 255) not in {
                        sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED,
                    }:
                        raise
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, .5)

    async def finish_receive_async(self, event, state):
        return await self._ledger_retry(self._settlement_slots, self.finish_receive, event, state)

    def finish_receive(self, event, state):
        return self.seen.finish_delivery("ingress", event.event_id, state)

    async def receive(self, event, handler):
        decision = self.admit(event)
        if decision is None:
            return False
        try:
            await handler(event, decision)
        except BaseException:
            self.finish_receive(event, "unknown")
            raise
        self.finish_receive(event, "completed")
        return True

    async def retract(self, notice):
        """Accept a withdrawal only from the active provider's verification boundary."""
        room = notice.conversation
        slot = self.connections.get(room.provider)
        if not slot or not slot.enabled or slot.provider.bot != room.bot:
            raise PermissionError("Inactive retraction provider")
        verifier = getattr(slot.provider, "verify_retraction", None)
        if Capability.RETRACT not in slot.provider.capabilities or not callable(verifier) or self.on_retraction is None:
            raise NotImplementedError("Message retraction is unavailable")
        async with slot.lock:
            if not slot.enabled or not await verifier(notice):
                raise PermissionError("Retraction was not verified")

            def admission():
                return self.permissions.conversation(notice.actor, room) if slot.enabled else None

            current = admission()
            if current is None:
                raise PermissionError("Retraction actor is outside the conversation")

            def allowed():
                latest = admission()
                return latest is not None and latest.principal_id == current.principal_id

            return await self.on_retraction(notice, current.principal_id, allowed)

    async def identity_reply(self, event, account, submit):
        """Send a response to an authenticated private identity operation."""
        target = event.conversation
        slot = self.connections[target.provider]
        async with slot.lock:
            if (not self.accepts(event) or target.kind is not ChatKind.PRIVATE
                    or event.sender != account or target.peer != account.subject):
                return None
            return await submit()

    def scoped_identity_invitation(self, event, admission, target, context, available, eligible, action, *, ttl=300):
        """Manage an exact-account challenge for a transport that polls specific peers."""
        current = self.authorize(event)
        if (event.conversation.kind is not ChatKind.PRIVATE or event.media or event.reply_to
                or current is None or current.principal_id != admission.principal_id
                or current.role < Role.MEMBER or target.provider.platform == event.sender.provider.platform
                or not available()):
            raise PermissionError("Binding account or route is no longer admitted")
        actor = event.sender
        if action == "cancel":
            return ("已取消此账号的待验证绑定。"
                    if self.identities.cancel_scoped_invitation(actor, target, context)
                    else "当前没有这项待验证绑定。"), None
        previous = self.identities.principal_id(target)
        if previous == current.principal_id:
            return "该账号已验证并关联到当前身份。", None
        if action == "status":
            return "该账号尚未关联到当前身份。", None
        if not eligible():
            return "该账号的业务授权已被撤销，请先联系主人核对。", None
        source = self.connections[actor.provider].provider
        native_bot = source.bot if getattr(source, "requires_native_access", False) else None
        try:
            return None, self.identities.invite(actor, actor, target, context=context, ttl=ttl, native_bot=native_bot)
        except PlatformAccountAlreadyLinked:
            return f"你已绑定该平台的账号，请先用 /unlink {target.provider.platform} 解除原绑定。", None
        except PermissionError:
            return "该账号当前不可绑定，请核对授权、原身份和已有的平台绑定。", None

    async def confirm_identity_proof(self, account, bot, context, digest, occurred, *, available, acknowledge):
        """Consume a verified private-transport proof and durably queue its receipt."""
        slot = self.connections.get(account.provider)
        if slot is None:
            raise PermissionError("Identity transport unavailable")

        async with slot.lock:
            await asyncio.to_thread(
                self.identities.confirm_scoped_invitation, account, digest, context, occurred,
                authorize=lambda: slot.enabled and slot.provider.bot == bot and available(),
                acknowledge=acknowledge)

    async def _daily_mode(self):
        from fat_fish.commands.usage_mode import read_mode
        return await asyncio.to_thread(read_mode, self.mode_directory) == "daily"

    async def send_binding_receipts(self, provider, bot, context, *, available, receipt):
        slot = self.connections.get(provider)
        if slot is None:
            return
        async with slot.lock:
            if not slot.enabled or slot.provider.bot != bot:
                return
            for ident, address in await asyncio.to_thread(self.identities.pending_binding_receipts, context):
                platform, instance, subject = json.loads(address)
                account = Account(ProviderId(platform, instance), subject)
                if account.provider != provider:
                    continue
                await self._send_binding_receipt(ident, account, context, available, receipt)

    async def _send_binding_receipt(self, ident, account, context, available, receipt):
        async def allowed():
            return (available(account.subject)
                    and await asyncio.to_thread(self.identities.binding_receipt_allowed, ident, account, context))

        scope = "identity-binding-receipt"
        claimed = await self._ledger_retry(self._claim_slots, self.seen.begin_delivery, scope, ident)
        if not claimed:
            # An earlier process may have submitted the message after claiming it.
            if await asyncio.to_thread(self.seen.delivery, scope, ident) == "processing":
                await self._ledger_retry(self._settlement_slots, self.seen.finish_delivery, scope, ident, "unknown")
            await asyncio.to_thread(self.identities.finish_binding_receipt, ident)
            return
        state = "unknown"
        try:
            if await allowed():
                state = "completed" if await receipt(account, IDENTITY_VERIFIED if await self._daily_mode() else "【系统】" + IDENTITY_VERIFIED, allowed) else "unknown"
            else:
                state = "terminal"
        except NotSubmitted:
            state = "terminal"
        except (OSError, ValueError):
            logger.info("Private identity receipt unavailable")
        finally:
            await self._ledger_retry(self._settlement_slots, self.seen.finish_delivery, scope, ident, state)
        await asyncio.to_thread(self.identities.finish_binding_receipt, ident)
        if state == "completed" and self.on_context_delivery is not None:
            slot = self.connections.get(account.provider)
            principal, role = await asyncio.to_thread(self.identities.resolve_principal, account)
            if slot is not None and principal and role is not Role.BLOCKED:
                room = Conversation(account.provider, slot.provider.bot, ChatKind.PRIVATE, account.subject, account.subject)
                self.record_context_delivery(principal, room, IDENTITY_VERIFIED)

    async def recover_replies(self):
        async with self._reply_recovery_lock:
            if not self._replies_recovered:
                await self._recover_pending_replies()
                self._replies_recovered = True

    async def _recover_pending_replies(self):
        for scope, operation, state, receipt in await asyncio.to_thread(self.reply_outbox.pending):
            current = await asyncio.to_thread(self.seen.delivery, scope, operation)
            if current is None and state == "retryable":
                await asyncio.to_thread(self.reply_outbox.remove, scope, operation)
                continue
            if current is None:
                await self._ledger_retry(self._claim_slots, self.seen.begin_delivery, scope, operation)
            if current in {None, "processing"}:
                settled = await self._ledger_retry(
                    self._settlement_slots, self.seen.finish_delivery, scope, operation, state, receipt=receipt,
                )
                if not settled:
                    logger.error("OneBot reply recovery could not settle a pending operation")
                    continue
                logger.info("Recovered OneBot reply settlement (%s)", state)
            await asyncio.to_thread(self.reply_outbox.remove, scope, operation)

    async def reply(self, event, admission, sequence, submit, *, check_on_submit=False,
                    ready=None, commit=None, after_submit=None, verify_receipt=None, persistent=False):
        """Dispatch a native envelope without losing its media or quote information."""
        scope = "reply:" + event.conversation.storage_key
        operation = event.event_id + ":" + str(sequence)
        if persistent:
            await self.recover_replies()
            key = (scope, operation)
            if key in self._active_native_replies:
                return None
            self._active_native_replies.add(key)
        try:
            return await self._reply(event, admission, scope, operation, submit, check_on_submit=check_on_submit,
                                     ready=ready, commit=commit, after_submit=after_submit,
                                     verify_receipt=verify_receipt, persistent=persistent)
        finally:
            if persistent:
                self._active_native_replies.discard(key)

    async def _reply(self, event, admission, scope, operation, submit, *, check_on_submit, ready, commit,
                     after_submit, verify_receipt, persistent):
        target = event.conversation
        slot = self.connections[target.provider]
        claim = asyncio.create_task(self._ledger_retry(
            self._claim_slots, self.seen.begin_delivery, scope, operation,
        ))
        reserved = False

        async def settle(state, *, receipt=None):
            kwargs = {"receipt": receipt} if receipt is not None else {}

            async def persist_and_settle():
                if reserved:
                    await self._ledger_retry(
                        self._outbox_slots, self.reply_outbox.record, scope, operation, state, receipt,
                    )
                settled = await self._ledger_retry(
                    self._settlement_slots, self.seen.finish_delivery, scope, operation, state, **kwargs,
                )
                if reserved and settled:
                    await asyncio.to_thread(self.reply_outbox.remove, scope, operation)

            await asyncio.shield(persist_and_settle())
        try:
            if not await asyncio.shield(claim):
                if persistent and await asyncio.to_thread(self.seen.delivery, scope, operation) == "processing":
                    # Earlier releases stored only the hashed key; this replay supplies its identity.
                    if not await asyncio.to_thread(self.reply_outbox.contains, scope, operation):
                        await settle("uncertain")
                return None
        except asyncio.CancelledError:
            if await claim:
                await settle("retryable")
            raise
        submitted = False

        def authorize(mark_submitted=True):
            nonlocal submitted
            current = self.authorize(event)
            if current is None or current.principal_id != admission.principal_id:
                raise asyncio.CancelledError("FFA reply authorization revoked")
            if mark_submitted:
                if commit is not None and not commit():
                    raise asyncio.CancelledError("FFA reply admission changed")
                submitted = True

        try:
            if persistent:
                reservation = asyncio.create_task(asyncio.to_thread(self.reply_outbox.reserve, scope, operation))
                try:
                    reserved = await asyncio.shield(reservation)
                except asyncio.CancelledError:
                    reserved = await reservation
                    raise
                if not reserved:
                    await settle("retryable")
                    return None
            if not check_on_submit:
                while True:
                    if ready is not None:
                        await ready()
                    await asyncio.to_thread(authorize, False)
                    if commit is None or commit():
                        submitted = True
                        break
            result = await submit(authorize)
        except DeliveryRejected:
            await settle("rejected")
            raise
        except BaseException:
            if reserved and submitted:
                await settle("uncertain")
            else:
                await settle("unknown" if submitted else "retryable")
            if submitted:
                slot.state = "unhealthy"
            raise
        receipt = None
        if submitted and isinstance(result, NativeReplyReceipt):
            receipt = result.message_id
        elif submitted and isinstance(result, dict):
            data = result.get("data", result)
            if isinstance(data, dict):
                value = data.get("message_id")
                if isinstance(value, (str, int)) and not isinstance(value, bool):
                    receipt = str(value)[:128]
        state = "retryable"
        if submitted:
            unverified = result is False or isinstance(result, NativeReplyReceipt) and not result.verified
            state = ("uncertain" if reserved else "unknown") if unverified else "submitted"
        await settle(state, receipt=receipt)
        if (state == "uncertain" and isinstance(result, NativeReplyReceipt) and verify_receipt is not None
                and await verify_receipt(result)):
            current = await asyncio.to_thread(self.authorize, event)
            if current is not None and current.principal_id == admission.principal_id:
                verified = await self._ledger_retry(
                    self._settlement_slots, self.seen.finish_delivery, scope, operation, "submitted",
                    expected="uncertain", receipt=receipt,
                )
                if verified:
                    result = NativeReplyReceipt(receipt, True)
        if after_submit is not None:
            await after_submit(result)
        return result

    async def send(self, actor: Account, target: Conversation, message: Outgoing, operation_id, *,
                   proactive=False, recheck=None, after_submit=None):
        identifier(operation_id)
        # SystemText reaching the transport is an explicit receipt, including
        # worker questions and approvals. Only the command router may defer it.
        slot = self.connections.get(target.provider)
        if not slot:
            raise LookupError("Unknown communication provider")
        async with slot.lock:
            if not slot.enabled or target.bot != slot.provider.bot:
                raise ConnectionError("Provider unavailable")
            admission = self.permissions.conversation(actor, target)
            if admission is None or (recheck is not None and not recheck()):
                raise PermissionError("Target outside actor scope")
            required = message.requirements | ({Capability.PUSH} if proactive else set())
            if not required <= slot.provider.capabilities:
                raise ValueError("Provider capability unavailable")
            scope = "outbound:" + target.storage_key
            if not self.seen.begin_delivery(scope, operation_id):
                return False
            def allowed():
                current = self.permissions.conversation(actor, target)
                return (slot.enabled and current is not None and current.principal_id == admission.principal_id
                        and (recheck is None or recheck()))

            if not allowed():
                self.seen.finish_delivery(scope, operation_id, "retryable")
                raise PermissionError("Target authorization revoked")
            checked = getattr(slot.provider, "send_checked", None)
            if not callable(checked):
                self.seen.finish_delivery(scope, operation_id, "retryable")
                raise PermissionError("Provider has no last-mile authorization contract")
            authorized = False

            def before_submit():
                nonlocal authorized
                if authorized:
                    raise PermissionError("Submission authorization already used")
                authorized = allowed()
                return authorized

            claimed = scope, operation_id
            self._inflight.add(claimed)
            try:
                receipt = await checked(target, message, before_submit)
                if not authorized:
                    raise RuntimeError("Provider returned without a successful submission check")
            except DeliveryRejected:
                self.seen.finish_delivery(scope, operation_id, "rejected")
                raise
            except NotSubmitted:
                self.seen.finish_delivery(scope, operation_id, "unknown" if authorized else "retryable")
                raise
            except BaseException:
                slot.state = "unhealthy"
                self.seen.finish_delivery(scope, operation_id, "unknown")
                raise
            finally:
                self._inflight.discard(claimed)
            native = receipt if isinstance(receipt, NativeReplyReceipt) and receipt.verified else None
            recorded = self.seen.finish_delivery(scope, operation_id, "submitted",
                                                receipt=native.message_id if native else None)
        if recorded:
            self.record_context_delivery(admission.principal_id, target, message)
            if after_submit is not None and native is not None:
                after_submit(native)
        if self.on_delivery is not None:
            try:
                await self.on_delivery(self, actor, target, operation_id, proactive=proactive)
            except Exception as exc:
                logger.warning("FFA delivery evidence skipped (%s)", type(exc).__name__)
        return True

    def record_context_delivery(self, principal, room, message):
        if self.on_context_delivery is not None:
            try:
                self.on_context_delivery(principal, room, message)
            except Exception as exc:
                logger.warning("FFA conversation receipt context skipped (%s)", type(exc).__name__)

    async def ready_for_push(self, target):
        slot = self.connections.get(target.provider)
        if slot is None:
            return False
        probe = getattr(slot.provider, "ready_for_push", None)
        if target.bot != slot.provider.bot:
            return False
        if slot.state == "start_failed":
            await self.enable(target.provider)
        async with slot.lock:
            return slot.enabled and await (probe(target) if probe else slot.provider.healthy())

    def outbound_state(self, target, operation_id):
        return self.seen.delivery("outbound:" + target.storage_key, operation_id)

    def outbound_receipt_id(self, target, operation_id):
        return self.seen.delivery_receipt_id("outbound:" + target.storage_key, operation_id)

    def reconcile_send(self, actor, target, operation_id, evidence, *, verify):
        """Trusted host only: verifier returns delivered, rejected or no conclusive evidence."""
        admission = self.permissions.conversation(actor, target)
        if admission is None:
            raise PermissionError("Target outside actor scope")
        state = verify(target, operation_id, evidence)
        if state not in {"delivered", "rejected"}:
            raise ValueError("Conclusive provider evidence required")
        current = self.permissions.conversation(actor, target)
        if current is None or current.principal_id != admission.principal_id:
            raise PermissionError("Target authorization revoked")
        scope = "outbound:" + target.storage_key
        if (scope, operation_id) in self._inflight:
            raise RuntimeError("Cannot reconcile a live submission")
        current = self.seen.delivery(scope, operation_id)
        return current in {"processing", "unknown", "submitted"} and self.seen.finish_delivery(
            scope, operation_id, state, expected=current)
