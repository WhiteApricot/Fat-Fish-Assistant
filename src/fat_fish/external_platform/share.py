"""Deliver a public link to the recipient bound to a trusted push."""

import asyncio
from dataclasses import asdict
import hashlib
import json
import math
from pathlib import Path

from fat_fish.communication.model import Capability, ChatKind, NotSubmitted, Outgoing
from fat_fish.external_platform.bili_comment_post import CommentIntent
from fat_fish.external_platform.comment_publication import comment_matches
from fat_fish.external_platform.policy import Channel, Destination, resolve_share
from fat_fish.external_platform.publication import PublicationStore


def scheduled_mention_description(offer):
    """Use the channel-bound recommendation text without its delivery link."""
    from fat_fish.external_platform.bili_public_text import recommendation_introduction

    block, _, link = offer.get("delivery_text", "").rpartition("\n")
    if link != offer["target"]:
        return None
    if offer["evidence"].get("fresh_video") is True:
        return recommendation_introduction(block)

    heading, _, synopsis = block.partition("\n")
    prefix = "已读内容推荐 · "
    if heading.startswith(prefix):
        heading = f"《{heading.removeprefix(prefix)}》可能合你胃口。"
    elif not heading.startswith("你可能会喜欢《"):
        return None
    synopsis = synopsis.removeprefix("内容概括（依据公开字幕）：")
    if len(synopsis) > 130:
        synopsis = synopsis[:129].rstrip() + "…"
    return recommendation_introduction(synopsis) or recommendation_introduction(heading)


class ShareDispatch:
    def __init__(self, runtime, store):
        self.runtime = runtime
        self.store = store

    def observed_messaging_route(self, principal, channel, source):
        if channel not in {Channel.QQ, Channel.LARK}:
            raise ValueError("Messaging conversation required")
        matches = []
        for address, slot in self.runtime.connections.copy().items():
            rooms = getattr(slot.provider, "observed_private_rooms", None)
            if (address.platform != channel.value or not slot.enabled or not callable(rooms)
                    or not {Capability.PUSH, Capability.TEXT} <= slot.provider.capabilities):
                continue
            for account in self.runtime.identities.accounts_for(principal, address):
                for room in rooms(account):
                    if (room.provider == address and room.bot == slot.provider.bot and room.kind is ChatKind.PRIVATE
                            and room.peer == account.subject):
                        matches.append((account, room))
        here = [entry for entry in matches if entry[1] == source]
        candidates = here or matches
        if len(candidates) != 1:
            raise PermissionError("No unique observed recipient conversation in the selected channel")
        return candidates[0]

    async def messaging_route(self, principal, channel, source):
        account, room = await asyncio.to_thread(self.observed_messaging_route, principal, channel, source)
        if not await self.runtime.ready_for_push(room):
            raise NotSubmitted("Selected recipient conversation is offline")
        slot = self.runtime.connections[room.provider]
        refresh = getattr(slot.provider, "refresh_delivery_access", None)
        if refresh is not None:
            await refresh(account, room, self.runtime.identities)
        return account, room

    async def messaging(self, token, principal, actor, channel, offer, source, *, authorize):
        account, room = await self.messaging_route(principal, channel, source)
        address = room.storage_key

        def allowed():
            slot = self.runtime.connections.get(room.provider)
            current = self.runtime.permissions.conversation(account, room)
            observed = getattr(slot.provider, "observed_private_rooms", None) if slot else None
            return (authorize() and slot is not None and slot.enabled and slot.provider.bot == room.bot
                    and current is not None and current.principal_id == principal
                    and self.runtime.identities.principal_id(account) == principal
                    and callable(observed) and room in observed(account))

        verified = await asyncio.to_thread(allowed)
        resolve_share(actor=actor, recipient=principal, channel=channel,
                      destination=Destination(principal, channel, address, verified, verified, True))
        if not await asyncio.to_thread(self.store.claim_share, token, principal, channel.value, address):
            return await asyncio.to_thread(self.store.share_state, token, channel.value, address) or "already_chosen"
        operation = "bili-share:" + token
        try:
            sent = await self.runtime.send(account, room, Outgoing(offer["target"]), operation,
                                           proactive=True, recheck=allowed)
        except NotSubmitted:
            state = self.runtime.outbound_state(room, operation)
            result = "unknown" if state in {"processing", "unknown"} else "not_submitted"
        except (PermissionError, ValueError):
            state = self.runtime.outbound_state(room, operation)
            result = "unknown" if state in {"processing", "unknown"} else "not_submitted"
        except OSError:
            result = "unknown"
        else:
            state = self.runtime.outbound_state(room, operation)
            result = "submitted" if sent or state in {"submitted", "delivered"} else "unknown"
        await asyncio.to_thread(self.store.finish_share, token, channel.value, address, result)
        return result

    async def bilibili_dm(self, token, principal, actor, offer, peer, *, authorize, publisher, reader, scheduled=False):
        channel = Channel.BILIBILI_DM
        permitted = await asyncio.to_thread(authorize)
        resolve_share(actor=actor, recipient=principal, channel=channel,
                      destination=Destination(principal, channel, peer, permitted, permitted, permitted))
        if not await asyncio.to_thread(self.store.claim_share, token, principal, channel.value, peer,
                                       scheduled=scheduled):
            return await asyncio.to_thread(self.store.share_state, token, channel.value, peer) or "already_chosen"

        submission_authorized = False

        async def allow_submission():
            nonlocal submission_authorized
            if submission_authorized or not await asyncio.to_thread(authorize):
                return False
            submission_authorized = True
            return True

        try:
            text = offer["delivery_text"] if scheduled else offer["target"]
            ident, stamp = await publisher.reply(peer, text, allow_submission)
        except NotSubmitted:
            if submission_authorized:
                return "unknown"
            await asyncio.to_thread(self.store.finish_share, token, channel.value, peer, "not_submitted")
            return "not_submitted"
        except (OSError, ValueError):
            return "unknown"

        if not submission_authorized:
            return "unknown"
        await asyncio.to_thread(self.store.finish_share, token, channel.value, peer, "unknown",
                                receipt=ident, receipt_time=stamp)
        return await self.reconcile_bilibili_dm(token, offer, peer, authorize=authorize, reader=reader,
                                                  scheduled=scheduled)

    async def reconcile_bilibili_dm(self, token, offer, peer, *, authorize, reader, scheduled=False):
        channel = Channel.BILIBILI_DM.value
        if not await asyncio.to_thread(authorize):
            return "unknown"
        receipt = await asyncio.to_thread(self.store.share_receipt, token, channel, peer)
        if not receipt:
            return await asyncio.to_thread(self.store.share_state, token, channel, peer) or "already_chosen"
        ident, stamp = receipt
        try:
            text = offer["delivery_text"] if scheduled else offer["target"]
            checked = await reader.verify_reply(peer, ident, text, stamp)
        except (OSError, ValueError):
            return "unknown"
        if checked and await asyncio.to_thread(authorize):
            await asyncio.to_thread(self.store.finish_share, token, channel, peer, "submitted", receipt=ident)
            return await asyncio.to_thread(self.store.share_state, token, channel, peer) or "unknown"
        return "unknown"

    async def bilibili_mention(self, token, principal, actor, intent, peer, *, authorize, publisher, scheduled=False):
        channel = Channel.BILIBILI_MENTION
        permitted = await asyncio.to_thread(authorize)
        resolve_share(actor=actor, recipient=principal, channel=channel,
                      destination=Destination(principal, channel, peer, permitted, permitted, permitted))
        offer = await asyncio.to_thread(self.store.share_offer, token, principal,
                                       scheduled_channel=channel.value if scheduled else None)
        if offer is None or offer["target"] != intent.target:
            raise PermissionError("Mention target is not the recipient's offered link")
        publications = None
        if scheduled:
            path = Path(self.store.path).with_name("ffa-external-operations.db")
            publications = await asyncio.to_thread(PublicationStore, path, self.store.clock)
        version = json.dumps({"account": publisher.account, "peer": peer, **asdict(intent)},
                             sort_keys=True, ensure_ascii=False)
        digest = hashlib.sha256(version.encode()).hexdigest()
        if not await asyncio.to_thread(self.store.claim_share, token, principal, channel.value, peer,
                                       digest=digest, mention_intent=version, scheduled=scheduled):
            return await asyncio.to_thread(self.store.share_state, token, channel.value, peer) or "already_chosen"
        submitted_at = None

        def check(account):
            nonlocal submitted_at
            if submitted_at is not None or account != publisher.account or not authorize():
                raise PermissionError("Mention authorization revoked")
            if publications is not None and not publications.claim_automatic_top_level(
                    account, intent, "scheduled_mention", token, shares=self.store.path):
                raise PermissionError("Automatic top-level comment already claimed")
            submitted_at = self.store.clock()

        try:
            ident = await publisher.submit(intent, check)
        except NotSubmitted:
            if submitted_at is not None:
                return "unknown"
            await asyncio.to_thread(self.store.finish_share, token, channel.value, peer, "not_submitted")
            return "not_submitted"
        except (OSError, ValueError):
            return "unknown"
        if submitted_at is None or not CommentIntent._id(ident):
            return "unknown"

        if not await asyncio.to_thread(self.store.finish_share, token, channel.value, peer, "unknown",
                                       receipt=ident, receipt_time=submitted_at):
            return "unknown"
        return await self.reconcile_bilibili_mention(token, principal, peer, authorize=authorize,
                                                     publisher=publisher, scheduled=scheduled)

    async def reconcile_bilibili_mention(self, token, principal, peer, *, authorize, publisher, scheduled=False):
        channel = Channel.BILIBILI_MENTION.value
        if not await asyncio.to_thread(authorize):
            return "unknown"
        offer = await asyncio.to_thread(self.store.share_offer, token, principal,
                                       scheduled_channel=channel if scheduled else None)
        if offer is None:
            return "already_chosen"
        receipt = await asyncio.to_thread(self.store.share_mention_receipt, token, principal, peer,
                                         scheduled=scheduled)
        if receipt is None:
            return await asyncio.to_thread(self.store.share_state, token, channel, peer) or "already_chosen"
        ident, submitted_at, digest, version = receipt
        if (not CommentIntent._id(ident) or type(submitted_at) not in {float, int}
                or not math.isfinite(submitted_at) or not 0 < submitted_at <= self.store.clock()
                or not isinstance(version, str) or hashlib.sha256(version.encode()).hexdigest() != digest):
            return "unknown"
        try:
            approved = json.loads(version)
            if (not isinstance(approved, dict) or approved.pop("account", None) != publisher.account
                    or approved.pop("peer", None) != peer):
                return "unknown"
            intent = CommentIntent(**approved)
            if intent.target != offer["target"] or not await asyncio.to_thread(authorize):
                return "unknown"
            row = await publisher.read_public(intent, ident)
        except (OSError, ValueError, TypeError):
            return "unknown"
        if (comment_matches(row, intent, ident, publisher.account, submitted_at, self.store.clock())
                and row.get("mentions") == [peer] and await asyncio.to_thread(authorize)):
            await asyncio.to_thread(self.store.finish_share, token, channel, peer, "submitted", receipt=ident)
            return await asyncio.to_thread(self.store.share_state, token, channel, peer) or "unknown"
        return "unknown"
