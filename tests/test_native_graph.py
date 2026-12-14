import unittest

from fat_fish.memory.native_graph import native_graph, native_id, native_recall


class NativeProjectionTests(unittest.TestCase):
    rows = [
        dict(id="opaque-a", text="甲", operation="private-op", kind="private"),
        dict(id="opaque-b", text="乙", operation="private-op", kind="private"),
        dict(id="3", text="丙", operation="another-op", kind="content_read", card={"url": "secret-url"}),
    ]

    def test_native_graph_and_focus(self):
        graph = native_graph(self.rows, {})
        self.assertNotIn("private-op", str(graph))
        self.assertNotIn("secret-url", str(graph))
        self.assertEqual(graph["summary"]["node_type_breakdown"], {"fact": 2, "summary": 1})
        edge, = graph["snapshot"]["edges"]
        ids = [native_id(row["id"]) for row in self.rows]
        self.assertEqual([edge["source"], edge["target"]], ids[:2])
        self.assertTrue(all(0 < ident < 2**53 for ident in ids))
        focus = native_graph(self.rows, {"memory_id": ids[1]})
        self.assertEqual(focus["matched_node_ids"], ids[1::-1])
        self.assertFalse(native_graph(self.rows, {"memory_id": -1})["nodes"])
        self.assertEqual(native_graph(self.rows, {"query": "乙"})["matched_node_ids"], [ids[1]])
        self.assertFalse(native_graph(self.rows, {"limit_nodes": 1})["edges"])

    def test_recall_rank_and_graph_identity(self):
        data = native_recall(dict(trace="trace", items=self.rows, k=1))
        card, = data["results"]
        self.assertEqual(card["memory_id"], native_graph(self.rows, {})["nodes"][0]["id"])
        self.assertEqual(card["content"], "甲")
        self.assertNotIn("operation", str(data))
        self.assertNotIn("opaque-a", str(data))
        self.assertNotIn("score", card)
        self.assertEqual(native_recall(dict(trace="empty", items=[]))["results"], [])
