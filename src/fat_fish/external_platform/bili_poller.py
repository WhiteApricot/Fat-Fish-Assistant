"""Read-only polling boundary for an authorized Bilibili private conversation."""

import asyncio
import logging
import re
import sqlite3
from dataclasses import dataclass
from time import monotonic

from fat_fish.communication.model import Account, ChatKind, Conversation, ProviderId, key


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BiliPrivatePage:
    bot: str
    peer: str
    cursor: str
    messages: tuple[dict, ...]
    withdrawn: tuple[str, ...] = ()


class BiliPrivatePoller:
    def __init__(self, inbox, *, fetch_page, authorize):
        self.inbox = inbox
        self.fetch_page = fetch_page
        self.authorize = authorize

    async def poll(self, *, instance, bot, peer, grant_revision=None):
        scope = {"instance": instance, "bot": bot, "peer": peer}
        if not await self.authorize(**scope):
            raise PermissionError("Bilibili DM scope not granted")
        old = await asyncio.to_thread(self.inbox.cursor, **scope)
        page = await self.fetch_page(bot=bot, peer=peer, cursor=old)
        if not isinstance(page, BiliPrivatePage) or (page.bot, page.peer) != (bot, peer):
            raise PermissionError("Bilibili DM page scope mismatch")
        if not await self.authorize(**scope):
            raise PermissionError("Bilibili DM grant was revoked during poll")
        return await asyncio.to_thread(
            self.inbox.stage, **scope, expected_cursor=old, next_cursor=page.cursor,
            rows=page.messages if old is not None else (), withdrawn=page.withdrawn, grant_revision=grant_revision,
        )




    async def deliver_ready(self, *, instance, bot, peer, runtime, handle, native=False):
        """Deliver only via the ordinary CommunicationRuntime ingress ledger."""
        scope = {"instance": instance, "bot": bot, "peer": peer}
        if not await self.authorize(**scope):
            raise PermissionError("Bilibili DM scope not granted")
        delivered = 0
        for event in await asyncio.to_thread(self.inbox.pending, **scope):
            if not await self.authorize(**scope):
                break

            async def handoff(message, admission):
                if (not await self.authorize(**scope)
                        or not await asyncio.to_thread(self.inbox.is_pending, message)):
                    raise PermissionError("Bilibili DM was withdrawn or revoked")
                await handle(message, admission)

            if native:
                await handoff(event, await asyncio.to_thread(runtime.authorize, event))
            else:
                await runtime.receive(event, handoff)
            # A boolean return alone does not prove a durable completion.
            state = await asyncio.to_thread(runtime.seen.delivery, "ingress", event.event_id)
            if state != "completed" and not (native and state in {"unknown", "uncertain"}):
                continue
            if await asyncio.to_thread(self.inbox.acknowledge, event):
                delivered += 1
        return delivered


class BiliDmService:
    """Poll explicitly granted conversations through the ordinary inbound runtime."""

    def __init__(self, *, instance, access, inbox, fetch_page, authorize_scope, handle, interval=30,
                 binding_reader=None, binding_receipt=None, binding_enabled=lambda: True, native=False,
                 task_reply=None):
        if not 5 <= interval <= 300:
            raise ValueError("Invalid Bilibili DM poll interval")
        self.instance = instance
        self.access = access
        self.inbox = inbox
        self.fetch_page = fetch_page
        self.authorize_scope = authorize_scope
        self.handle = handle
        self.native = native
        self.binding_reader = binding_reader
        self.binding_receipt = binding_receipt
        self.task_reply = task_reply
        self.binding_enabled = binding_enabled
        self.interval = interval
        self.idle_interval = max(interval, 180)
        self.last_verified_poll = 0
        self._peer_polls = {}
        self._runner = None

    def start(self, runtime):
        if self.binding_reader is not None:
            runtime.identity_binding_routes[self.binding_provider.platform] = self
        if self._runner is None or self._runner.done():
            self._runner = asyncio.create_task(self._run(runtime))

    async def close(self):
        runner = self._runner
        if runner is not None:
            runner.cancel()
            await asyncio.gather(runner, return_exceptions=True)
            self._runner = None
        self._peer_polls.clear()

    async def _run(self, runtime):
        while True:
            try:
                await self.poll_once(runtime, respect_schedule=True)
            except (OSError, ValueError, sqlite3.Error):
                logger.warning("Bilibili DM cycle unavailable")
            await asyncio.sleep(self.interval)

    def discard_closed(self, peer):
        revision = self.access.closed_dm_revision(peer)
        if revision is not None:
            self.inbox.bind_grant(instance=self.instance, bot=self.access.bot, peer=peer, revision=revision)

    async def poll_once(self, runtime, *, respect_schedule=False):
        if self.native:
            def sync():
                bindings = runtime.identities.verified_chat_bindings(self.binding_provider)
                self.access.sync_chat_bindings(bindings)

            await asyncio.to_thread(sync)
        closed = await asyncio.to_thread(self.access.closed_dm_grants)
        for peer, revision in closed:
            await asyncio.to_thread(self.inbox.bind_grant, instance=self.instance, bot=self.access.bot,
                                    peer=peer, revision=revision)
        grants = await asyncio.to_thread(self.access.dm_grants)
        if respect_schedule:
            self._peer_polls = {grant: self._peer_polls[grant] for grant in grants if grant in self._peer_polls}
        for peer, revision in grants:
            grant = (peer, revision)
            due, delay = self._peer_polls.get(grant, (0, self.interval))
            if respect_schedule and monotonic() < due:
                continue
            active = False
            try:
                active = await self._poll_peer(runtime, peer, revision)
            except (OSError, ValueError, sqlite3.Error):
                logger.warning("Bilibili DM conversation unavailable")
            if respect_schedule:
                delay = self.interval if active else min(self.idle_interval, delay * 2)
                self._peer_polls[grant] = (monotonic() + delay, delay)
        if self.binding_reader is not None:
            await self.poll_bindings(runtime)

    @property
    def binding_provider(self):
        return ProviderId("bilibili", self.instance)

    @property
    def binding_bot(self):
        return self.access.bot

    @property
    def binding_context(self):
        return key("bilibili-private-binding", self.instance, self.access.bot)

    def valid_binding_target(self, peer):
        return bool(re.fullmatch(r"[1-9][0-9]{0,23}", peer)) and peer != self.access.bot

    def binding_allowed(self, peer):
        return not self.access.has_explicit_permissions(peer)

    async def poll_bindings(self, runtime):
        address = self.binding_provider
        slot = runtime.connections.get(address)
        bot = self.access.bot
        if not self.binding_enabled() or slot is None or not slot.enabled or slot.provider.bot != bot:
            return
        context = self.binding_context
        for peer in await asyncio.to_thread(runtime.identities.scoped_invitation_peers, context):
            scope = {"instance": self.instance, "bot": bot, "peer": peer}
            try:
                if not await self.authorize_scope(**scope) or not await asyncio.to_thread(self.binding_allowed, peer):
                    continue
                proofs = await self.binding_reader(bot=bot, peer=peer)
                if not slot.enabled or not await self.authorize_scope(**scope):
                    continue
                target = Account(address, peer)
                for proof in proofs:
                    try:
                        await runtime.confirm_identity_proof(
                            target, bot, context, proof["digest"], proof["ts"],
                            available=lambda: self.binding_enabled() and self.binding_allowed(peer),
                            acknowledge=self.binding_receipt is not None)
                    except (PermissionError, ValueError):
                        continue
                    break
            except (OSError, ValueError, sqlite3.Error):
                logger.warning("Bilibili private binding proof unavailable")
        if self.binding_receipt is not None:
            await runtime.send_binding_receipts(
                address, bot, context,
                available=lambda peer: self.binding_enabled() and self.binding_allowed(peer),
                receipt=self.binding_receipt)

    def live_dm(self, runtime, peer):
        row = self.access.dm_state(peer)
        if row is None:
            return None
        revision, binding = row
        if binding and runtime.identities.verified_chat_bindings(self.binding_provider).get(peer) != binding:
            return None
        return revision

    def memory_authorized(self, runtime, account, room, principal):
        slot = runtime.connections.get(self.binding_provider)
        current, role = runtime.identities.resolve_principal(account)
        return (room.kind is ChatKind.PRIVATE and room.provider == account.provider == self.binding_provider
                and room.bot == self.binding_bot and room.peer == account.subject and room.thread == "dm"
                and slot is not None and slot.enabled and slot.provider.bot == room.bot
                and self.binding_enabled() and current == principal and role.value >= 0
                and self.live_dm(runtime, room.peer) is not None)

    async def _poll_peer(self, runtime, peer, revision):
        scope = {"instance": self.instance, "bot": self.access.bot, "peer": peer}
        address = ProviderId("bilibili", self.instance)
        slot = runtime.connections.get(address)
        if slot is None or not slot.enabled or slot.provider.bot != self.access.bot:
            return
        account = Account(address, peer)
        room = Conversation(address, self.access.bot, ChatKind.PRIVATE, peer, "dm")

        async def authorize(**candidate):
            live = await asyncio.to_thread(self.live_dm, runtime, peer)
            return (candidate == scope and slot.enabled and live == revision
                    and await self.authorize_scope(**scope))

        if not await authorize(**scope):
            return
        if not await asyncio.to_thread(self.inbox.bind_grant, **scope, revision=revision):
            return
        poller = BiliPrivatePoller(self.inbox, fetch_page=self.fetch_page, authorize=authorize)
        await poller.poll(**scope, grant_revision=revision)
        self.last_verified_poll = monotonic()
        async def handle(message, admission):
            if admission is None:
                return

            async def can_reply():
                if not await authorize(**scope):
                    return False
                current = await asyncio.to_thread(runtime.authorize, message)
                return (current is not None and current.principal_id == admission.principal_id
                        and await asyncio.to_thread(self.inbox.is_pending, message))

            if not await can_reply():
                raise PermissionError("Bilibili DM chat permission was revoked")
            await self.handle(message, admission, can_reply)

        if not await authorize(**scope):
            return
        if not await asyncio.to_thread(self.inbox.pending, **scope):
            return
        await asyncio.to_thread(runtime.identities.observe, account)
        runtime.identities.set_native_access(account, room, allowed=True)
        try:
            return await poller.deliver_ready(**scope, runtime=runtime, handle=handle, native=self.native)
        finally:
            runtime.identities.set_native_access(account, room, allowed=False)


class WhalePrivateReader:
    """Spawn the read-only bridge with an independently provisioned Bot profile."""

    def __init__(self, *, tools, profile, bot):
        from pathlib import Path

        self.tools = Path(tools)
        self.profile = Path(profile)
        self.bot = bot
        if not self.tools.is_absolute() or not self.profile.is_absolute():
            raise ValueError("Bilibili DM tool and profile paths must be absolute")

    async def fetch(self, *, bot, peer, cursor):
        if bot != self.bot:
            raise PermissionError("Bilibili DM requested a different Bot")
        from fat_fish.integrations.bilibili_read import _finish_blocking_read

        return await _finish_blocking_read(self._fetch, peer, cursor)

    async def bot_follows(self, *, peer):
        from fat_fish.integrations.bilibili_read import _finish_blocking_read

        data = await _finish_blocking_read(self._request, peer, "", "relationship")
        return data.get("bot_follows") is True

    async def refresh_relationship(self, access, *, peer, authorize=None):
        from fat_fish.integrations.bilibili_read import _finish_blocking_read

        if access.bot != self.bot:
            raise PermissionError("Relationship store belongs to another Bot")
        if authorize is not None and not await asyncio.to_thread(authorize):
            raise PermissionError("Relationship observation revoked")
        revision = await asyncio.to_thread(access.revision, peer)
        data = await _finish_blocking_read(self._request, peer, "", "relationship")
        return await asyncio.to_thread(access.observe_relationship, peer, authenticated_bot=self.bot,
                                       bot_follows=data.get("bot_follows"), peer_follows=data.get("peer_follows"),
                                       revision=revision, authorize=authorize)

    async def verify_reply(self, peer, ident, body, timestamp):
        import hashlib
        import json
        from fat_fish.integrations.bilibili_read import _finish_blocking_read

        payload = await _finish_blocking_read(self._request, peer, json.dumps({"id": ident}), "receipt")
        return (payload.get("id") == ident and type(payload.get("ts")) is int
                and timestamp <= payload["ts"] <= timestamp + 60
                and payload.get("body_sha256") == hashlib.sha256(body.encode()).hexdigest())

    async def binding_proofs(self, *, bot, peer):
        from fat_fish.integrations.bilibili_read import _finish_blocking_read

        if bot != self.bot:
            raise PermissionError("Bilibili DM requested a different Bot")
        payload = await _finish_blocking_read(self._request, peer, "", "binding")
        proofs = payload.get("proofs")
        if (not isinstance(proofs, list) or len(proofs) > 30 or any(
                not isinstance(row, dict) or not isinstance(row.get("digest"), str)
                or not re.fullmatch(r"[a-f0-9]{64}", row["digest"])
                or type(row.get("ts")) not in {int, float} for row in proofs)):
            raise ValueError("Invalid Bilibili binding proof")
        return tuple(proofs)

    def _request(self, peer, cursor, mode):
        import json
        from pathlib import Path
        from subprocess import TimeoutExpired

        from fat_fish.integrations.bilibili_read import _run_read_process, whale_tool_environment

        bridge = Path(__file__).with_name("bili_dm_history.mjs")
        try:
            result = _run_read_process(
                ["node", str(bridge), str(self.tools), self.bot, peer, cursor or "", mode],
                cwd=self.tools, env=whale_tool_environment(self.profile),
            )
        except TimeoutExpired:
            raise OSError("Bilibili DM bridge timed out") from None
        if result.returncode or len(result.stdout) > 2_000_000:
            raise OSError("Bilibili DM history unavailable")
        payload = json.loads(result.stdout)
        if not isinstance(payload, dict) or payload.get("bot") != self.bot or payload.get("peer") != peer:
            raise PermissionError("Bilibili DM evidence accounts do not match")
        return payload

    def _fetch(self, peer, cursor):
        payload = self._request(peer, cursor, "history")
        return BiliPrivatePage(self.bot, peer, payload["cursor"], tuple(payload["messages"]),
                               tuple(payload["withdrawn"]))
