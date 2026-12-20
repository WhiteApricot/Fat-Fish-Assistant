import unittest

from diagnostics.xhs_evidence import Detail, review_action


NOTE, BOT, OWNER, OTHER, ROOT, CHILD, SECOND = [str(i) * 24 for i in range(1, 8)]


def comment(cid, author, parent=None):
    row = dict(id=cid, userInfo=dict(userId=author), noteId=NOTE, content="@bot",
               status=0, invalid=False, subComments=[])
    if parent:
        row["targetComment"] = dict(id=parent["id"], userInfo=parent["userInfo"].copy())
        parent["subComments"].append(row)
    return row


def note(*rows, author=OWNER):
    return dict(note=dict(noteId=NOTE, title="example", desc="test", user=dict(userId=author),
                          imageList=[dict(width=900, height=1200), dict(width=800, height=900)]),
                comments=dict(list=list(rows)))


class TestEvidence(unittest.TestCase):
    def test_images_in_source_order(self):
        self.assertEqual(Detail(note(), NOTE).images, ((900, 1200), (800, 900)))

    def test_native_mentions_only(self):
        detail = Detail(note(comment(ROOT, OTHER)), NOTE)
        self.assertIsNone(detail.relation(ROOT, BOT))
        self.assertIsNone(detail.relation(ROOT, BOT, verified_mentions={(CHILD, BOT)}))
        self.assertEqual(detail.relation(ROOT, BOT, verified_mentions={(ROOT, BOT)}), "mention")

    def test_direct_and_sibling(self):
        root = comment(ROOT, BOT)
        child = comment(CHILD, OWNER, root)
        sibling = comment(SECOND, OTHER, root)
        sibling["targetComment"] = dict(id=CHILD, userInfo=child["userInfo"])
        detail = Detail(note(root, author=BOT), NOTE)
        self.assertEqual(detail.relation(CHILD, BOT), "direct")
        self.assertIsNone(detail.relation(SECOND, BOT))
        self.assertIsNone(detail.relation(ROOT, BOT, verified_mentions={(ROOT, BOT)}))

    def test_own_top_level_only(self):
        root = comment(ROOT, OWNER)
        comment(CHILD, OTHER, root)
        detail = Detail(note(root, author=BOT), NOTE)
        self.assertEqual(detail.relation(ROOT, BOT), "own_note")
        self.assertIsNone(detail.relation(CHILD, BOT))

    def test_invalid_or_unknown_status(self):
        for changes in (dict(invalid=True), dict(status=-1), dict(status=2),
                        dict(status=False), dict(content=" ")):
            root = comment(ROOT, OTHER)
            root.update(changes)
            self.assertIsNone(Detail(note(root, author=BOT), NOTE).relation(ROOT, BOT))

    def test_ambiguous_objects(self):
        root = comment(ROOT, OWNER)
        with self.assertRaises(ValueError):
            Detail(note(root), OTHER)
        with self.assertRaises(ValueError):
            Detail(note(root, root), NOTE)
        root["noteId"] = OTHER
        with self.assertRaises(ValueError):
            Detail(note(root), NOTE)

    def test_no_parent_fallback(self):
        root = comment(ROOT, BOT)
        child = comment(CHILD, OTHER, root)
        child["targetComment"]["userInfo"]["userId"] = OWNER
        self.assertIsNone(Detail(note(root), NOTE).relation(CHILD, BOT))
        del child["targetComment"]
        with self.assertRaises(ValueError):
            Detail(note(root), NOTE)

    def test_cross_thread(self):
        root = comment(ROOT, BOT)
        other = comment(SECOND, OWNER)
        child = comment(CHILD, OTHER, other)
        child["targetComment"] = dict(id=ROOT, userInfo=root["userInfo"])
        self.assertIsNone(Detail(note(root, other), NOTE).relation(CHILD, BOT))

    def test_cycle_with_matching_ids(self):
        root = comment(ROOT, OWNER)
        child = comment(CHILD, OTHER, root)
        sibling = comment(SECOND, BOT, root)
        child["targetComment"] = dict(id=SECOND, userInfo=sibling["userInfo"])
        sibling["targetComment"] = dict(id=CHILD, userInfo=child["userInfo"])
        self.assertIsNone(Detail(note(root), NOTE).relation(CHILD, BOT))

    def test_recheck_exact_reply_even_when_status_unknown(self):
        root = comment(ROOT, OWNER)
        child = comment(CHILD, BOT, root)
        child["status"] = -1
        detail = Detail(note(root), NOTE)
        found = detail.observe(BOT, "@bot", ROOT)
        self.assertEqual(found.id, CHILD)
        self.assertFalse(found.active)
        self.assertIsNone(detail.observe(BOT, "@bot"))
        self.assertIsNone(detail.observe(BOT, "changed", ROOT))
        comment(SECOND, BOT, root)
        self.assertIsNone(Detail(note(root), NOTE).observe(BOT, "@bot", ROOT))

    def test_model_does_not_supply_missing_evidence(self):
        self.assertEqual(review_action("answer", evidence_complete=False, trusted_relation=None), "unknown")
        self.assertEqual(review_action("reply", evidence_complete=True, trusted_relation=None), "skip")
        self.assertEqual(review_action("reply", evidence_complete=True, trusted_relation="direct"), "reply")
        self.assertEqual(review_action("send", evidence_complete=True, trusted_relation="direct"), "skip")
