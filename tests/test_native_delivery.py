import asyncio
import sys
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from fat_fish.integrations.native_delivery import (
    push_scope, reply_scope, route_session, send_authorized,
)


class Session:
    platform_name = platform_id = "qq"
    peer = "42"

    def __str__(self):
        return f"{self.platform_id}:FriendMessage:{self.peer}"


class NativeDeliveryTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.session = Session()
        self.platform = NS(meta=lambda: NS(id="qq"))
        self.chain = NS(chain=[])
        self.event = NS(unified_msg_origin=str(self.session), send=AsyncMock(),
                        get_extra=lambda key, default: default)

    async def send(self):
        return await route_session(self.platform, self.session, self.chain)

    async def test_checked_reply_and_scope_expiry(self):
        with reply_scope(self.event, lambda: True):
            self.assertTrue(await self.send())
            self.session.peer = "43"
            with self.assertRaises(PermissionError):
                await self.send()
            self.session.peer = "42"
            task = asyncio.create_task(self.send())
        with self.assertRaises(PermissionError):
            await task
        self.event.send.assert_awaited_once_with(self.chain)

    async def test_platform_and_turn_revocation(self):
        with reply_scope(self.event, lambda: False):
            with self.assertRaises(PermissionError):
                await self.send()
        self.platform.meta = lambda: NS(id="lark")
        with reply_scope(self.event, lambda: True):
            with self.assertRaises(PermissionError):
                await self.send()
        self.event.send.assert_not_called()

    async def test_transport_permit_cannot_be_reused_or_inherited(self):
        async def native(origin, chain):
            with self.assertRaises(PermissionError):
                await asyncio.create_task(self.send())
            self.assertIsNone(await self.send())
            with self.assertRaises(PermissionError):
                await self.send()
            return True
        self.assertTrue(await send_authorized(native, str(self.session), self.chain))

    async def test_scheduled_send_binds_operation_and_rechecks(self):
        class Plain:
            text = "test"
        self.chain.chain = [Plain()]
        target = NS(provider="qq", bot="bot")
        provider = NS(bot="bot", outbound_origin=lambda room: str(self.session))
        runtime = NS(connections={"qq": NS(provider=provider)}, send=AsyncMock(return_value=True))
        with patch.dict(sys.modules, {"astrbot.api.message_components": NS(Plain=Plain)}):
            with push_scope(runtime, "actor", target, "job", lambda: True):
                self.assertTrue(await self.send())
                with self.assertRaises(PermissionError):
                    await self.send()
            self.assertTrue(runtime.send.await_args.kwargs["proactive"])
            self.assertEqual(runtime.send.await_args.args[2].text, "test")
            with push_scope(runtime, "actor", target, "job2", lambda: True):
                runtime.connections.clear()
                with self.assertRaises(PermissionError):
                    await self.send()
        runtime.send.assert_awaited_once()
