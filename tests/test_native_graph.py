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

    def test_graph_channel_filter_precedes_focus_search_and_full_graph(self):
        from fat_fish.memory.page_queries import BOT_CHANNEL, PRIVATE_CHANNEL

        rows = [*self.rows, dict(self.rows[0], id="reading", kind="content_read", readonly=True, text="阅读卡")]
        bot_id = native_id("reading")
        for options in ({}, {"full_graph": "true"}, {"query": "阅读"}, {"memory_id": bot_id}):
            graph = native_graph(rows, dict(options, session_id=BOT_CHANNEL))
            self.assertEqual([n["id"] for n in graph["nodes"]], [bot_id])
            self.assertEqual(graph["summary"]["memory_count"], 1)
            self.assertEqual(graph["edges"], [])
            self.assertNotIn("甲", str(graph))
        for options in ({"query": "甲"}, {"memory_id": native_id("opaque-a")}):
            graph = native_graph(rows, dict(options, session_id=BOT_CHANNEL))
            self.assertEqual(graph["snapshot"]["memories"], [])
            self.assertFalse(graph["matched_node_ids"])
        self.assertEqual(len(native_graph(rows, {"session_id": PRIVATE_CHANNEL})["nodes"]), 3)
        self.assertEqual(len(native_graph(rows, {"session_id": ""})["nodes"]), 4)
        self.assertFalse(native_graph(rows, {"session_id": "unknown"})["nodes"])

    def test_recall_rank_and_graph_identity(self):
        data = native_recall(dict(trace="trace", items=self.rows, k=1))
        card, = data["results"]
        self.assertEqual(card["memory_id"], native_graph(self.rows, {})["nodes"][0]["id"])
        self.assertEqual(card["content"], "甲")
        self.assertNotIn("operation", str(data))
        self.assertNotIn("opaque-a", str(data))
        self.assertNotIn("score", card)
        self.assertEqual(native_recall(dict(trace="empty", items=[]))["results"], [])
