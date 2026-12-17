import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import time
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from fat_fish.work.context import artifact_evidence
from fat_fish.work.file_followup import prepare
from fat_fish.integrations.text_files import upload_attachments, release_attachments


class FileFollowup(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        task, ident = str(uuid4()), str(uuid4())
        self.path = root / f"{task}.{ident}.bin"
        raw = ("标题\n" + "底稿" * 2600 + "\n结尾").encode()
        self.path.write_bytes(raw)
        meta = dict(filename="notes.txt", artifact_id=ident, size=len(raw),
                    sha256=hashlib.sha256(raw).hexdigest(), content_type="text/plain")
        row = dict(worker_id="pc", action="file.get", id=task, seq=3, state="succeeded",
                   result=json.dumps(dict(artifact=meta)))
        self.state = {}
        self.event = NS(unified_msg_origin="test", get_extra=self.state.get, set_extra=self.state.__setitem__)
        self.room = NS(storage_key="s", provider="qq")
        self.message = NS(text="最后一行是啥？", conversation=self.room, media=(), reply_to=None)
        self.runtime = NS(outbound_state=lambda *_: "submitted", outbound_receipt_id=lambda *_: "abc",
                          connections={"qq": NS(provider=NS(verify_private_file_quote=AsyncMock(return_value=True)))})
        self.service = NS(transport=NS(link=NS(worker_id="pc")), artifacts=NS(path=root),
                          store=NS(list_for=lambda _: [row], artifact=lambda *a, **k: dict(meta, path=str(self.path))))
        self.gateway = NS(_work_service=self.service, _sent_work_files={("a", "s"): [(time.monotonic(), task)]},
                          context=NS())
        self.meta = meta

    async def follow(self, decision="1"):
        with (patch("fat_fish.work.file_followup.Requester.from_admission"),
              patch("fat_fish.work.file_followup.resolve"),
              patch("fat_fish.work.file_followup.classify_scoped_intent", return_value=decision) as classify):
            await prepare(self.gateway, self.runtime, self.event, self.message, NS(principal_id="a"), lambda: True)
            return classify.await_args.kwargs if classify.await_count else None

    async def test_original_reopened_and_released(self):
        for parent in (None, "abc"):
            self.state.clear()
            self.message.reply_to = parent
            await self.follow()
            self.assertTrue(self.state["_ffa_material"])
            paths = NS(get_astrbot_temp_path=lambda: str(self.path.parent))
            with patch.dict("sys.modules", {"astrbot.core.utils.astrbot_path": paths}):
                await upload_attachments(self.event, self.gateway.context, lambda: True)
            doc, = self.state["_ffa_document_texts"]
            self.assertEqual(doc["text"], self.path.read_text(encoding="utf8"))
            self.assertIn("3 行", doc["读取范围"])
            await release_attachments(self.event)
            self.assertFalse(self.state["_ffa_document_parts"])

    async def test_unrelated_or_uncertain_question_passes_through_after_screenshot(self):
        conversation = NS(user_id="test", content=[
            {"role": "user", "content": "已撤回"},
            {"role": "assistant", "content": "旧回复"},
            {"role": "user", "content": [{"type": "text", "text": "看看这个界面"},
                                         {"type": "image_url", "image_url": "secretbytes"},
                                         {"type": "text", "text": "injected"}]},
            {"role": "assistant", "content": "这是 Typora 的设置页"},
            {"role": "tool", "content": "tool result"},
        ])
        self.gateway.context.conversation_manager = NS(
            get_curr_conversation_id=AsyncMock(return_value="room"),
            db=NS(get_conversation_by_id=AsyncMock(return_value=conversation)))
        self.state["_ffa_filter_recalled_history"] = lambda rows: rows[2:]
        self.message.text = "什么意思？"
        for choice in ("other", None, "unclear"):
            call = await self.follow(choice)
            self.assertEqual(call["data"]["近期对话（从旧到新）"], [
                {"角色": "user", "有图片": True, "文字": "看看这个界面"},
                {"角色": "assistant", "有图片": False, "文字": "这是 Typora 的设置页"},
            ])
            self.assertNotIn("_ffa_document_parts", self.state)
            self.assertNotIn("_ffa_work_read_notice", self.state)
        conversation.user_id = "other-room"
        call = await self.follow("other")
        self.assertEqual(call["data"]["近期对话（从旧到新）"], [])

    async def test_quoted_file_unrelated_question_does_not_claim_turn(self):
        self.message.reply_to = "abc"
        for choice in ("other", None):
            await self.follow(choice)
            self.assertFalse(self.state)

    async def test_unknown_revoked_or_changed_never_read(self):
        await self.follow("other")
        self.assertFalse(self.state)
        self.message.reply_to = "unknown"
        await self.follow()
        self.assertFalse(self.state)
        self.message.reply_to = "abc"
        self.runtime.connections["qq"].provider.verify_private_file_quote.return_value = False
        await self.follow()
        self.assertFalse(self.state)
        self.message.reply_to = None
        self.path.write_bytes(b"changed")
        await self.follow()
        self.assertIn("_ffa_work_read_notice", self.state)
        self.assertNotIn("_ffa_document_parts", self.state)

    def test_complete_and_partial_are_distinct(self):
        text = "one\n"
        data = dict(artifact=self.meta, file_excerpt=text, file_complete=True, file_chars=4, file_lines=1)
        self.assertTrue(artifact_evidence(data, self.meta)["file_complete"])
        self.assertFalse(artifact_evidence(dict(data, file_chars=5000), self.meta)["file_complete"])
        self.assertFalse(artifact_evidence(dict(data, file_complete=False), self.meta)["file_complete"])
