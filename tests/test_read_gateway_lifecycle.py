import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from fat_fish.external_platform.gateway import (
    ProviderReadiness, ReadCapability, ReadCondition, ReadGateway, ReadRequest,
)


class ReadGatewayLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_calls_keep_authority_and_focused_reader_local(self):
        gateway = ReadGateway()
        public = AsyncMock(return_value="public source")
        normal = AsyncMock(return_value="credentialed")
        gateway.register("bili", SimpleNamespace(read_target=normal, read_public_target=public),
                         capabilities=set(ReadCapability))
        private_request = ReadRequest("bili", "owner room", "first", ReadCapability.ACCOUNT)
        public_request = ReadRequest("bili", "other room", "second")
        started, release = asyncio.Event(), asyncio.Event()
        audit = []

        async def owner_auth(request):
            audit.append(("owner", request.scope))
            return request == private_request

        async def public_auth(request):
            audit.append(("public", request.scope))
            return request == public_request

        async def focused_reader(target):
            self.assertEqual(target, "first")
            started.set()
            await release.wait()
            return "owner focused result"

        first = asyncio.create_task(gateway.read(private_request, authorize=owner_auth, reader=focused_reader))
        await started.wait()
        self.assertEqual(await gateway.read(public_request, authorize=public_auth, public_only=True), "public source")
        release.set()
        self.assertEqual(await first, "owner focused result")
        self.assertEqual(audit, [("owner", "owner room"), ("public", "other room"),
                                 ("public", "other room"), ("owner", "owner room")])
        public.assert_awaited_once_with("second")
        normal.assert_not_awaited()

    async def test_inventory_reports_scoped_health_and_cooldown_without_probing(self):
        now = [10.0]
        gateway = ReadGateway(AsyncMock(return_value=True), clock=lambda: now[0])
        read = AsyncMock(return_value="evidence")
        gateway.register("bili", SimpleNamespace(read_target=read), capabilities=set(ReadCapability))
        gateway.register("other", SimpleNamespace(read_target=read))
        self.assertEqual([entry.platform for entry in gateway.inventory()], ["bili", "other"])
        public, account = gateway.effective_capabilities("bili")
        self.assertEqual((public.condition, account.condition), (ReadCondition.UNVERIFIED,) * 2)
        self.assertTrue(public.accepts_new_reads)
        self.assertEqual(gateway.effective_capabilities("other")[1].condition, ReadCondition.UNSUPPORTED)
        gateway.report_health("bili", ReadCapability.ACCOUNT, ReadCondition.RATE_LIMITED, ttl=30, retry_after=8)
        limited = gateway.effective_capabilities("bili")[1]
        self.assertEqual(limited.retry_after_seconds, 8)
        self.assertFalse(limited.accepts_new_reads)
        with self.assertRaises(LookupError):
            await gateway.read(ReadRequest("bili", "room", "target", ReadCapability.ACCOUNT))
        read.assert_not_awaited()
        self.assertEqual(await gateway.read(ReadRequest("bili", "room", "target")), "evidence")
        now[0] = 18
        self.assertEqual(gateway.effective_capabilities("bili")[1].condition, ReadCondition.UNVERIFIED)

    async def test_drain_rejects_new_reads_and_closes_after_inflight_finishes(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def read(_):
            started.set()
            await release.wait()
            return "evidence"

        gateway = ReadGateway(AsyncMock(return_value=True))
        gateway.register("bili", SimpleNamespace(read_target=read))
        request = ReadRequest("bili", "room", "target")
        task = asyncio.create_task(gateway.read(request))
        await started.wait()
        gateway.drain("bili")
        view, = gateway.inventory()
        self.assertEqual((view.readiness, view.in_flight), (ProviderReadiness.DRAINING, 1))
        with self.assertRaises(LookupError):
            await gateway.read(request)
        release.set()
        self.assertEqual(await task, "evidence")
        view, = gateway.inventory()
        self.assertEqual((view.readiness, view.in_flight), (ProviderReadiness.DISABLED, 0))

    async def test_hard_disable_and_recovered_health_cannot_release_old_reads(self):
        changes = (
            lambda g: (g.set_enabled("bili", False), g.set_enabled("bili", True)),
            lambda g: (g.report_health("bili", ReadCapability.PUBLIC, ReadCondition.DENIED),
                       g.report_health("bili", ReadCapability.PUBLIC, ReadCondition.AVAILABLE)),
        )
        for interrupt in changes:
            started, release = asyncio.Event(), asyncio.Event()

            async def read(_):
                started.set()
                await release.wait()
                return "stale evidence"

            gateway = ReadGateway(AsyncMock(return_value=True))
            gateway.register("bili", SimpleNamespace(read_target=read))
            task = asyncio.create_task(gateway.read(ReadRequest("bili", "room", "target")))
            await started.wait()
            interrupt(gateway)
            release.set()
            with self.assertRaises(PermissionError):
                await task
            self.assertEqual(gateway.inventory()[0].in_flight, 0)
