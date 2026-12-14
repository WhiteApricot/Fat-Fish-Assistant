import asyncio
import tempfile
import time
from unittest.mock import patch, AsyncMock
import unittest
from pathlib import Path
from types import SimpleNamespace

from fat_fish.memory.page_api import ManagedPage
from fat_fish.memory.runtime import MemoryRuntime, Scope
from test_memory_runtime import FaultBackend


class PageFixture(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.backend = FaultBackend()
        self.allowed = True
        self.runtime = MemoryRuntime(Path(tmp.name) / "test.sqlite", lambda: self.backend,
                                     authorize_source=lambda r, p: self.allowed and r == "verified")
        await self.runtime.start()
        self.addAsyncCleanup(self.runtime.close)
        self.scope = Scope("tenant", "bot", "private", "principal")
        self.bridge = SimpleNamespace(runtime=self.runtime, options=lambda: {"enabled": True})
        self.page = ManagedPage(None, ())
        self.page.bridge = lambda: self.bridge
        auth = await self.page.dispatch("session", "admin", {})
        self.token = auth["session"]
        self.assertTrue(self.page.approve(auth["challenge"], self.runtime, self.scope, "verified"))
        self.assertFalse(self.page.approve(auth["challenge"], self.runtime, self.scope, "verified"))

    async def call(self, path, **data):
        return await self.page.dispatch(path, "admin", dict(data, session=self.token))

    async def wait_for_commit(self, operation):
        for _ in range(100):
            state = await self.call("jobs", operation=operation)
            if state["state"] == "committed":
                return
            await asyncio.sleep(.03)
        self.fail("Publication did not complete")


class PageContract(PageFixture):
    async def test_native_dashboard_without_chat_challenge(self):
        self.page.dashboard_scope = lambda: (self.scope, "verified")
        native = self.page.dispatch_native
        with self.assertRaises(PermissionError):
            await native("memories", "", {})
        result = await self.call("memories/create", text="验收代号海星")
        await self.wait_for_commit(result["operation"])
        response = await native("memories", "admin", {"keyword": "海星"})
        self.assertEqual(response["total"], 1)
        item, = response["items"]
        self.assertEqual(item["summary"], "验收代号海星")
        detail = await native("memories/detail", "admin", {"memory_id": str(item["id"])})
        self.assertEqual(detail["text"], item["summary"])
        self.assertEqual((await native("stats", "admin", {}))["total_memories"], 1)
        with self.assertRaises(LookupError):
            await native("memories/batch-delete", "other", {"memory_ids": [item["id"]]})
        self.page.dashboard_scope = lambda: (Scope("tenant", "bot", "group", "other"), "verified")
        with self.assertRaises(PermissionError):
            await native("memories", "admin", {})

    async def test_native_edit_reaches_chat_and_rejects_stale_edits(self):
        self.page.dashboard_scope = lambda: (self.scope, "verified")
        native = self.page.dispatch_native
        result = await self.call("memories/create", text="海星")
        await self.wait_for_commit(result["operation"])
        item, = (await native("memories", "admin", {}))["items"]
        key = dict(memory_id=item["id"], field="structured")
        with self.assertRaises(NotImplementedError):
            await native("memories/update", "admin", dict(key, value=dict(content="更正", status="archived")))
        lineage = await native("memories/<memory_id>/lineage", "admin", {}, memory_id=str(item["id"]))
        self.assertEqual(lineage["memory"]["text"], "海星")
        await native("memories/update", "admin", dict(key, value=dict(content="青桔")))
        with self.assertRaises(LookupError):
            await native("memories/update", "admin", dict(key, value=dict(content="过期编辑")))
        self.assertEqual((await native("channels", "admin", {}))["channels"][0]["memory_count"], 1)
        hits = await self.runtime.recall("青桔", (self.scope,), require_keywords=True)
        self.assertEqual([h.text for h in hits], ["青桔"])
        self.assertFalse(await self.runtime.recall("海星", (self.scope,), require_keywords=True))
        current, = (await native("memories", "admin", {}))["items"]
        await native("memories/batch-delete", "admin", {"memory_ids": [current["id"]]})
        self.assertFalse(await self.runtime.recall("青桔", (self.scope,), require_keywords=True))

    async def test_approval_required_and_revoked(self):
        with self.assertRaises(PermissionError):
            await self.page.dispatch("stats", "admin", {})
        with self.assertRaises(PermissionError):
            await self.page.dispatch("stats", "other", {"session": self.token})
        with self.assertRaises(PermissionError):
            await self.page.dispatch("readiness", None, {})
        self.assertTrue((await self.call("readiness"))["ready"])
        self.bridge.options = lambda: {}
        self.assertEqual((await self.call("readiness"))["state"], "disabled")
        self.bridge.options = lambda: {"enabled": True}
        self.allowed = False
        with self.assertRaises(PermissionError):
            await self.call("memories")
        self.allowed = True
        self.page.sessions[self.token].deadline = time.monotonic() - 1
        with self.assertRaises(PermissionError):
            await self.call("memories")

    async def test_create_correct_recall_and_delete(self):
        result = await self.call("memories/create", text="初始内容")
        await self.wait_for_commit(result["operation"])
        self.assertEqual((await self.call("memories/create", text="初始内容"))["status"], "duplicate")
        first, = (await self.call("memories", query="初始"))["items"]
        self.assertEqual((await self.call("stats"))["total"], 1)
        newer = await self.call("memories/update", **dict(first, text="新内容"))
        with self.assertRaises(LookupError):
            await self.call("memories/update", **dict(first, text="过期更正"))
        await self.wait_for_commit(newer["operation"])
        recall = await self.call("recall/test", query="新内容")
        hit, = recall["items"]
        self.assertEqual((await self.call("traces/stats"))["hits"], 1)
        self.assertNotIn("新内容", str(await self.call("memories/export")))
        self.assertEqual(len((await self.call("graph/query"))["nodes"]), 1)
        target = await self.call("memories/detail", id=hit["id"])
        self.assertEqual(target["text"], "新内容")
        with self.assertRaises(LookupError):
            await self.call("memories/detail", id=first["id"])
        preview = await self.call("memories/batch-delete", **target)
        self.assertEqual((await self.call("stats"))["total"], 1)
        await self.call("memories/batch-delete", **target, confirmation=preview["confirmation"])
        self.assertEqual((await self.call("stats"))["total"], 0)
        self.assertEqual((await self.call("traces/stats"))["hits"], 0)
        with self.assertRaises(PermissionError):
            await self.page.dispatch("traces/<trace_id>", "admin", {"session":self.token}, trace_id=recall["trace"])
        self.assertFalse((await self.call("recall/test", query="新内容"))["items"])

    async def test_atomic_batch_rechecks_selection(self):
        for text in ("first", "second"):
            result = await self.call("memories/create", text=text)
            await self.wait_for_commit(result["operation"])
        targets = (await self.call("memories"))["items"]
        with self.assertRaises(LookupError):
            await self.call("memories/batch-delete", targets=[targets[0], dict(targets[1], id="other")])
        preview = await self.call("memories/batch-delete", targets=targets)
        with self.assertRaises(PermissionError):
            await self.call("memories/batch-delete", targets=targets[:1], confirmation=preview["confirmation"])
        self.assertEqual((await self.call("stats"))["total"], 2)
        preview = await self.call("memories/batch-delete", targets=targets)
        await self.call("memories/batch-delete", targets=targets, confirmation=preview["confirmation"])
        self.assertEqual((await self.call("stats"))["total"], 0)

    async def test_native_registration_preserves_other_owners(self):
        paths = []
        ctx = SimpleNamespace(registered_web_apis=paths, register_web_api=lambda *args: paths.append(args))
        routes = [("readiness", "get_readiness", ["GET"], "plugin")]
        page = ManagedPage(SimpleNamespace(context=ctx), routes)
        page.register_routes()
        count = len(paths)
        page.register_routes()
        self.assertEqual(len(paths), count)
        paths.append(("/other", lambda: None, ["GET"], "other"))
        page.close()
        self.assertEqual([entry[0] for entry in paths], ["/other"])



    async def test_native_methods_reject_unbound_dashboard(self):
        # Pinned LivingMemory 2.16.2 declaration order, including both profile aliases.
        contracts = [
            ("readiness", "GET"),
            ("stats", "GET"),
            ("usage", "GET"),
            ("channels", "GET"),
            ("adapters/assign", "POST"),
            ("memories", "GET"),
            ("memories/detail", "GET"),
            ("memories/update", "POST"),
            ("memories/resummarize", "POST"),
            ("memories/export", "POST"),
            ("memories/import", "POST"),
            ("memories/batch-delete", "POST"),
            ("memories/batch-update", "POST"),
            ("recall/test", "POST"),
            ("traces", "GET"),
            ("traces/stats", "GET"),
            ("traces/<trace_id>", "GET"),
            ("memories/<memory_id>/lineage", "GET"),
            ("graph/overview", "GET"),
            ("graph/query", "POST"),
            ("backups", "GET"),
            ("prompts", "GET"),
            ("prompts/detail", "GET"),
            ("prompts/update", "POST"),
            ("prompts/reset", "POST"),
            ("prompts/default", "GET"),
            ("config", "GET"),
            ("config/update", "POST"),
            ("consolidation/status", "GET"),
            ("consolidation/run", "POST"),
            ("profiles", "GET"),
            ("profiles/detail", "GET"),
            ("profiles/history", "GET"),
            ("profiles/update", "PUT POST"),
            ("profiles/delete", "DELETE POST"),
            ("profiles/pending", "GET"),
            ("profiles/pending/resolve", "POST"),
            ("external/status", "GET"),
            ("external/keys", "GET"),
            ("external/keys", "POST"),
            ("external/keys/<key_id>", "DELETE"),
            ("external/audit", "GET"),
            ("external/keys/revoke", "POST"),
            ("external/health", "GET"),
            ("external/personas", "GET"),
            ("external/recall", "POST"),
            ("external/memories", "POST"),
            ("external/memories/<memory_id>", "GET"),
            ("external/memories/<memory_id>/archive", "POST"),
        ]
        request = SimpleNamespace(username="admin", body=AsyncMock(return_value=b"{}"),
                                  json=AsyncMock(return_value={}))
        self.assertEqual(sum(len(methods.split()) for _, methods in contracts), 51)
        with patch.dict("sys.modules", {"astrbot.api.web": SimpleNamespace(request=request)}):
            for path, methods in contracts:
                for method in methods.split():
                    with self.subTest(path=path, method=method):
                        request.method = method
                        response = await self.page._handler(path)()
                        if path == "readiness":
                            self.assertTrue(response["data"]["ready"])
                        else:
                            self.assertEqual(response["code"], "forbidden")
