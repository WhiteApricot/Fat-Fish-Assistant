"""Only the original desktop task may be queried after a lost bridge reply."""
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from aiohttp import web

from fat_fish_worker.handoff import EngineError, run_desktop_dsh


class DesktopRecoveryTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []
        self.live = True
        self.task = str(uuid4())
        self.context = SimpleNamespace(task_id=self.task, authorized=lambda: self.live,
                                       live=lambda: self.live, progress=AsyncMock(), bind_native=Mock())
        self.complete = {"state": "succeeded", "summary": "done", "session_id": "ffa-work-" + self.task}
        app = web.Application()
        app.router.add_post("/v1/{route}", self.serve)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        self.options = {"desktop": {"port": runner.addresses[0][1], "app_verified": True}}
        self.enterContext(patch("fat_fish_worker.handoff.read_desktop_token", return_value="a" * 43))

    async def serve(self, request):
        route = request.match_info["route"]
        body = await request.json()
        self.assertEqual(body["task_id"], self.task)
        if route != "start":
            self.assertEqual(body, {"task_id": self.task})
        self.calls.append(route)
        item = self.responses.pop(0)
        if item == "slow":
            await asyncio.sleep(6.25)
            return web.json_response({"state": "starting"})
        if item in ("drop", "revoke"):
            if item == "revoke":
                self.live = False
            request.transport.abort()
            return web.Response()
        if isinstance(item, int):
            return web.Response(status=item)
        return web.json_response(item)

    async def run_bridge(self, *responses):
        self.responses = list(responses)
        return await run_desktop_dsh(self.options, Path.cwd(), "fixture", self.context)

    async def test_lost_start_then_lost_status_recovers_without_duplicate_prompt(self):
        result = await self.run_bridge("drop", "drop", self.complete)
        self.assertEqual(result.summary, "done")
        self.assertEqual(self.calls, ["start", "status", "status"])
        self.context.bind_native.assert_called_once()

    async def test_accepted_start_outlives_http_timeout(self):
        result = await self.run_bridge("slow", self.complete)
        self.assertEqual(result.summary, "done")
        self.assertEqual(self.calls, ["start", "status"])
        self.context.bind_native.assert_called_once()

    async def test_lost_poll_keeps_native_session(self):
        result = await self.run_bridge({"state": "starting"}, "drop", self.complete)
        self.assertTrue(result.can_continue)
        self.assertEqual(self.calls, ["start", "status", "status"])

    async def test_revoke_stops_instead_of_recovering(self):
        with self.assertRaisesRegex(EngineError, "permission_denied"):
            await self.run_bridge("revoke", {"state": "cancelled"})
        self.assertEqual(self.calls, ["start", "cancel"])

    async def test_persistent_disconnect_still_confirms_stop(self):
        with self.assertRaisesRegex(EngineError, "native_app_unavailable"):
            await self.run_bridge("drop", "drop", "drop", {"state": "cancelled"})
        self.assertEqual(self.calls, ["start", "status", "status", "cancel"])

    async def test_authorization_or_policy_rejection_is_not_retried(self):
        for code in (403, 409):
            self.calls.clear()
            with self.assertRaisesRegex(EngineError, "native_app_unavailable"):
                await self.run_bridge(code)
            self.assertEqual(self.calls, ["start"])
