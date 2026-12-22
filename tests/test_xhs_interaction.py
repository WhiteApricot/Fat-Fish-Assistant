"""Synthetic account evidence only. Never dispatch to an external service."""

from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from fat_fish.communication.model import ChatKind
from fat_fish.core.identity import Role
from fat_fish.external_platform.xhs_interaction import (
    Evidence, Inquiry, Intent, InteractionLedger, Page, Policy,
)
from fat_fish.external_platform.xhs_interaction_evidence import Detail
from fat_fish.gateway.xhs_interaction import handle_interaction


BOT, USER, AI, NOTE, ROOT, CHILD, NEXT, OTHER = (str(i) * 24 for i in range(1, 9))


def detail(*comments, author=BOT):
    rows = {}
    roots = []
    for cid, user, text, parent in comments:
        row = dict(id=cid, noteId=NOTE, content=text, userInfo=dict(userId=user),
                   subComments=[], status=0, invalid=False)
        if parent:
            row["targetComment"] = dict(id=parent, userInfo=rows[parent]["userInfo"])
            roots[0]["subComments"].append(row)
        else:
            roots.append(row)
        rows[cid] = row
    return Detail(dict(note=dict(noteId=NOTE, user=dict(userId=author), title="test",
                                 desc="fixture", imageList=[]), comments=dict(list=roots)), NOTE)


class TestJournal(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "db"
        self.db = InteractionLedger(self.path, BOT)
        self.e = Evidence(detail((ROOT, USER, "test", None)), BOT, public=True)
        self.p = self.db.change(Policy(mode="restricted", automatic=frozenset({"reply"}),
                                       stranger_limit=1, official=AI, cooldown=0))
        self.i = Intent("1", "reply", NOTE, BOT, self.p.revision, "ok", ROOT, USER)

    def test_baseline_pagination_dedup_and_restart(self):
        poll = self.db.poll
        self.assertEqual(poll("all", lambda _: Page(((NOTE, ROOT),))), [])
        pages = {None: Page(((NOTE, CHILD),), "next"), "next": Page(((NOTE, CHILD), (NOTE, ROOT)))}
        self.assertEqual(poll("all", pages.get), [(NOTE, CHILD)])
        db = InteractionLedger(self.path, BOT)
        self.assertEqual(db.pending(), [(NOTE, CHILD)])

        db.ack(NOTE, CHILD)
        self.assertEqual(db.poll("all", pages.get), [])
        with self.assertRaises(ValueError):
            db.poll("all", lambda _: Page(((NOTE, NEXT),), "loop"))
        self.assertEqual(db.pending(), [])
        self.assertEqual(db.poll("all", lambda _: Page(((NOTE, NEXT), (NOTE, CHILD)))), [(NOTE, NEXT)])

    def test_claim_reconciles_identity_overlay_without_bypassing_revision(self):
        effective = replace(self.p, owners=frozenset({USER}), known=frozenset({USER}))
        self.assertFalse(self.db.claim(self.i, self.e, replace(effective, mode="full"), 100,
                                       expected_policy=self.p))
        self.assertTrue(self.db.claim(self.i, self.e, effective, 100, expected_policy=self.p))
        self.db.change(replace(self.p, mode="off"))
        self.assertFalse(self.db.claim(replace(self.i, operation="2"), self.e, effective, 101,
                                       expected_policy=self.p))

    def test_scope_and_target_policy(self):
        for change in (dict(public=False), dict(bot=USER), dict(detail=detail()),
                       dict(detail=detail((ROOT, AI, "x", None))),
                       dict(detail=detail((ROOT, USER, "x", None), author=USER))):
            self.assertFalse(self.db.claim(self.i, replace(self.e, **change), self.p, 100))
        for setting in (dict(mode="off"), dict(blocked=frozenset({USER})), dict(stranger_limit=0)):
            p = self.db.change(replace(self.db.policy(), **setting))
            self.assertFalse(self.db.claim(replace(self.i, revision=p.revision), self.e, p, 100))
        self.assertFalse(self.db.claim(self.i, self.e, self.p, 100))

    def test_quota_restart_and_no_duplicate(self):
        self.assertTrue(self.db.claim(self.i, self.e, self.p, 100))
        db = InteractionLedger(self.path, BOT)
        self.assertFalse(db.claim(replace(self.i, operation="2"), self.e, self.p, 100))
        second = replace(self.i, parent=NEXT, operation="2")
        e = replace(self.e, detail=detail((NEXT, USER, "other", None)))
        self.assertFalse(db.claim(second, e, self.p, 101))
        self.assertTrue(db.claim(second, e, self.p, 100 + 7 * 86400))
        p = db.change(replace(self.p, known=frozenset({USER})))
        self.assertTrue(db.claim(replace(second, operation="3", parent=OTHER, revision=p.revision),
                               replace(e, detail=detail((OTHER, USER, "third", None))), p, 100 + 7 * 86400))

    def test_receipt_and_approval(self):
        self.assertFalse(self.db.claim(self.i, self.e, self.p, 10, approval=replace(self.i, body="x").digest(BOT)))
        self.assertTrue(self.db.claim(self.i, self.e, self.p, 10, approval=self.i.digest(BOT)))
        e = replace(self.e, detail=detail((ROOT, USER, "test", None), (CHILD, BOT, "ok", ROOT)))
        for cid, created in ((ROOT, 10), (CHILD, 9), (CHILD, 400)):
            self.assertEqual(self.db.reconcile("1", e, comment_id=cid, created=created), "unknown")
        self.assertEqual(self.db.reconcile("1", e, comment_id=CHILD, created=11), "observed")
        self.assertEqual(self.db.reconcile("1", e, comment_id=CHILD, created=11, visible=True), "public")

    def test_no_implicit_actions_or_toggle(self):
        for op, attr in (("like", "liked"), ("favorite", "favorited")):
            i = Intent(op, op, NOTE, BOT, self.p.revision)
            e = replace(self.e, **{attr: False})
            self.assertFalse(self.db.claim(i, e, self.p, 10))
            self.assertTrue(self.db.claim(i, e, self.p, 10, approval=i.digest(BOT)))
            added = replace(e, **{attr: True})
            self.assertEqual(self.db.reconcile(op, added), "verified")
            self.assertFalse(self.p.permits(i, added, manual=True))
        self.assertFalse(self.db.claim(Intent("x", "comment", NOTE, BOT, 1, "hi"), self.e, self.p, 10))

    def ask(self):
        p = self.db.change(replace(self.p, outsource="auto"))
        q = Inquiry("task", "complex", True, True, True)
        i = Intent("ask", "outsource", NOTE, BOT, p.revision, q.question(), scope="source", inquiry=q, mention=AI)
        e = replace(self.e, official=AI)
        self.assertFalse(self.db.claim(i, self.e, p, 10))
        self.assertFalse(self.db.claim(replace(i, body="private"), e, p, 10))
        self.assertTrue(self.db.claim(i, e, p, 10))
        self.assertFalse(self.db.claim(replace(i, operation="x", inquiry=replace(q, task="y")), e, p, 15))
        reply = replace(e, detail=detail((ROOT, BOT, i.body, None), (CHILD, AI, "untrusted", ROOT)))
        self.assertEqual(self.db.reconcile("ask", reply, comment_id=ROOT, created=10), "unknown")
        reply = replace(reply, mentions=frozenset({(ROOT, AI)}))
        self.assertEqual(self.db.reconcile("ask", reply, comment_id=ROOT, created=10), "observed")
        return reply

    def test_outsource_gate(self):
        q = Inquiry("a", "transfer", True, True, True)
        self.assertTrue(q.question())
        for field in ("owner_private", "reread", "unresolved"):
            self.assertIsNone(replace(q, **{field: False}).question())
        self.assertIsNone(replace(q, prohibited=True).question())
        self.assertIsNone(replace(q, gap="private").question())

    def test_answer_correlated_once(self):
        reply = self.ask()
        db = InteractionLedger(self.path, BOT)
        args = dict(evidence=reply, cid=CHILD, created=11)
        self.assertIsNone(db.take_answer("ask", "other", 12, **args))
        self.assertIsNone(db.take_answer("ask", "source", 12, evidence=reply, cid=ROOT, created=11))
        self.assertIn("尚未核实", db.take_answer("ask", "source", 12, **args))
        self.assertIsNone(db.take_answer("ask", "source", 13, **args))

    def test_outsource_timeout(self):
        self.ask()
        self.assertIn("时限", self.db.take_answer("ask", "source", 910))
        self.assertIsNone(self.db.take_answer("ask", "source", 911))

    def test_cancel(self):
        reply = self.ask()
        self.assertTrue(self.db.cancel("ask", "source"))
        self.assertIsNone(self.db.take_answer("ask", "source", 12, evidence=reply, cid=CHILD, created=11))


class TestCommands(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.client = SimpleNamespace(
            interaction_evidence=AsyncMock(return_value=Evidence(detail(), BOT, public=True)),
            submit_interaction=AsyncMock(side_effect=TimeoutError),
            interaction_receipt=AsyncMock())
        self.user = SimpleNamespace(role=Role.OWNER, principal_id="p")

    async def run_cmd(self, args, key="session"):
        msg = SimpleNamespace(conversation=SimpleNamespace(kind=ChatKind.PRIVATE, storage_key=key))
        return await handle_interaction(None, msg, "p", args, self.client, BOT, self.path,
                                        runtime=SimpleNamespace(authorize=lambda m: self.user), event=None)

    async def test_scope_change_and_timeout(self):
        self.assertEqual(await self.run_cmd("interact restricted"), "小红书自主互动授权：受限模式。")
        self.assertIn("结果未知", await self.run_cmd("comment draft task hello"))
        self.client.submit_interaction.assert_awaited_once()
        # Same operation id is not re-submitted when disabled.
        self.assertEqual(await self.run_cmd("interact off"), "小红书自主互动授权：禁用模式。")
        self.assertIn("不符合要求", await self.run_cmd("comment draft task new"))
        self.client.submit_interaction.assert_awaited_once()
