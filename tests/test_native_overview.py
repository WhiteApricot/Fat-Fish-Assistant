import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fat_fish.memory.native_page import native_result


class OverviewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.scope = SimpleNamespace(kind="private", namespace="private-scope")
        self.runtime = Mock()
        self.session = SimpleNamespace(scope=self.scope, runtime=self.runtime)

    async def request(self, path):
        return await native_result(None, path, self.session, {}, {})

    async def test_stats_only_visible_publications(self):
        self.runtime.backend.scan.return_value = [
            {"id": key, "metadata": {"importance": score, "ffa_operation_id": operation}}
            for key, score, operation in (("a", .7, "op"), ("b", 1, "op"), ("c", .2, "stale"),
                                          ("hidden", .4, "op"))]
        rows = [dict(id=key, operation="op", text="private body") for key in "abc"]
        with patch("fat_fish.memory.native_overview.publications", return_value=rows) as visible:
            stats = await self.request("stats")
        visible.assert_called_once_with(self.runtime, self.scope)
        self.runtime.backend.scan.assert_called_once_with(self.scope.namespace)
        self.assertEqual(stats["status_breakdown"], dict(active=3, archived=0, deleted=0))
        self.assertEqual(stats["recent_sessions"], [dict(session_id="我的私聊", message_count=3)])
        self.assertEqual((stats["graph_nodes"], stats["graph_edges"]), (3, 2))
        buckets = stats["importance_distribution"]
        self.assertEqual((sum(buckets.values()), buckets["7-8"], buckets["9-10"]), (2, 1, 1))
        self.assertNotIn("private", str(stats))

    async def test_empty_and_restricted(self):
        self.runtime.backend.scan.return_value = []
        with patch("fat_fish.memory.native_overview.publications", return_value=[]):
            self.assertEqual((await self.request("stats"))["recent_sessions"], [])
        self.assertEqual((await self.request("backups"))["backups"], [])
        self.assertFalse((await self.request("consolidation/status"))["config"]["enabled"])
        self.scope.kind = "group"
        for path in ("stats", "consolidation/status", "backups"):
            with self.assertRaises(PermissionError):
                await self.request(path)
