import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from fat_fish.adapters.astrbot_communication import convert
from fat_fish.communication.model import Account, ProviderId
from fat_fish.gateway.platform_gateway import PlatformGateway
from test_communication import NativeEvent, Reply, VerifiedProvider


class PendingPublicationIntentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        private = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.gateway = PlatformGateway(private=private)
        self.runtime = self.gateway.communication()
        self.addCleanup(self.runtime.seen.close)
        self.provider_id = ProviderId("lark", "office")
        self.provider = VerifiedProvider(self.provider_id)
        self.runtime.register(self.provider)
        await self.runtime.enable(self.provider_id)
        self.owner = Account(self.provider_id, "32")
        identities = self.runtime.identities
        identities.confirm_owner_challenge(self.owner, identities.issue_owner_challenge(self.owner))
        self.actor = (identities.principal_id(self.owner), self.owner.storage_key)
        self.sequence = 100
        self.time = 30
        self.gateway.pending.clock = lambda: self.time
        self.room = convert(NativeEvent()).conversation
        self.model = AsyncMock()
        self.gateway.context = SimpleNamespace(
            get_using_provider_async=AsyncMock(return_value=SimpleNamespace(text_chat=self.model)),
        )
        self.gateway._deliver_publication_preview = AsyncMock(return_value=("text", "a" * 64))

    async def run_message(self, text, *, parts=()):
        self.sequence += 1
        event = NativeEvent(text=text, ident=str(self.sequence), parts=parts)
        downstream = AsyncMock()
        await self.gateway.run(event, downstream)
        return event, downstream

    async def create_draft(self):
        event, downstream = await self.run_message("/bili publish draft 初稿，写得正式。")
        downstream.assert_not_awaited()
        self.assertTrue(event.stopped)
        pending = self.gateway.pending.peek(self.actor, self.room.storage_key)
        self.assertEqual(pending[1], "bili-dynamic")
        return pending

    async def test_indirect_edit_uses_scoped_context_and_renews_exact_version(self):
        original = await self.create_draft()
        self.gateway.context.conversation_manager = SimpleNamespace(
            get_curr_conversation_id=AsyncMock(return_value="conversation"),
            get_conversation=AsyncMock(return_value=SimpleNamespace(
                user_id="office:FriendMessage:32", history=json.dumps([
                    {"role": "user", "content": "这段写给熟悉的读者看"},
                    {"role": "assistant", "content": "明白，可以轻松一些"},
                ], ensure_ascii=False),
            )),
        )
        self.model.side_effect = [
            SimpleNamespace(completion_text="edit"), SimpleNamespace(completion_text="这回就轻松聊聊。"),
        ]
        self.time += 5
        event, downstream = await self.run_message("有点官话，别这么板正。")
        downstream.assert_not_awaited()
        self.assertTrue(event.stopped)
        classification = self.model.await_args_list[0].kwargs
        inputs = json.loads(classification["prompt"])
        self.assertIsNone(classification["func_tool"])
        self.assertIn("已送达最新", inputs["程序回执"])
        self.assertEqual(inputs["同一私聊近期消息"][0]["文字"], "这段写给熟悉的读者看")
        self.assertEqual(inputs["当前主人消息"], "有点官话，别这么板正。")
        pending = self.gateway.pending.peek(self.actor, self.room.storage_key)
        self.assertEqual(pending[2][:2], (original[2][0], 2))
        self.assertNotEqual(pending[2][2], original[2][2])
        self.assertEqual(pending[3], self.time + 90)

    async def test_natural_confirmation_only_gives_command_and_cancel_sends_once(self):
        original = await self.create_draft()
        event, downstream = await self.run_message("确认")
        downstream.assert_not_awaited()
        self.model.assert_not_awaited()
        self.assertTrue(event.stopped)
        self.assertEqual(len(event.sent), 1)
        self.assertIn("/confirm", event.sent[0])
        self.assertEqual(original, self.gateway.pending.peek(self.actor, self.room.storage_key))

        event, downstream = await self.run_message("取消。")
        downstream.assert_not_awaited()
        self.model.assert_not_awaited()
        self.assertTrue(event.stopped)
        self.assertEqual(event.sent, ["【系统】已取消待确认操作。"])
        self.assertIsNone(self.gateway.pending.peek(self.actor, self.room.storage_key))

    async def test_unrelated_chat_and_ambiguous_followup_do_not_mutate_preview(self):
        original = await self.create_draft()
        self.model.side_effect = [
            SimpleNamespace(completion_text="chat"), SimpleNamespace(completion_text="anything else"),
        ]
        event, downstream = await self.run_message("把预览按钮挪到左边应该好看些，你觉得呢？")
        downstream.assert_awaited_once()
        self.assertFalse(event.stopped)
        self.assertEqual(original, self.gateway.pending.peek(self.actor, self.room.storage_key))

        event, downstream = await self.run_message("啊，那个……")
        downstream.assert_not_awaited()
        self.assertTrue(event.stopped)
        self.assertEqual(len(event.sent), 1)
        self.assertIn("请告诉我怎么改", event.sent[0])
        self.assertEqual(original, self.gateway.pending.peek(self.actor, self.room.storage_key))

    async def test_expiry_during_classification_prevents_revision(self):
        original = await self.create_draft()

        async def expire(**_):
            self.time = original[3]
            return SimpleNamespace(completion_text="edit")

        self.model.side_effect = expire
        event, downstream = await self.run_message("再短点。")
        downstream.assert_not_awaited()
        self.model.assert_awaited_once()
        self.assertIn("变化或过期", event.sent[0])
        self.gateway._deliver_publication_preview.assert_awaited_once()
        self.assertIsNone(self.gateway.pending.peek(self.actor, self.room.storage_key))

    async def test_different_quoted_preview_cannot_cancel_latest(self):
        del self.gateway._deliver_publication_preview

        async def native_receipt(event, room, result, original_send):
            await original_send(result)
            return {"message_id": "42"}

        self.provider.reply_native = native_receipt
        original = await self.create_draft()
        captured, native_id, digests = self.gateway._bili_draft_quotes[(self.actor, self.room.storage_key)]
        digest = digests[0]
        self.assertEqual(captured, original)
        self.assertEqual(native_id, "42")
        self.provider.verify_private_bot_quote = AsyncMock(return_value=("41", digest))
        event, downstream = await self.run_message("取消", parts=(Reply("41", "900"),))
        downstream.assert_not_awaited()
        self.assertIn("无法核对为当前预览", event.sent[0])
        self.assertEqual(original, self.gateway.pending.peek(self.actor, self.room.storage_key))

        self.provider.verify_private_bot_quote.return_value = ("42", digest)
        event, downstream = await self.run_message("取消", parts=(Reply("42", "900"),))
        downstream.assert_not_awaited()
        self.assertEqual(event.sent, ["【系统】已取消待确认操作。"])
        self.assertIsNone(self.gateway.pending.peek(self.actor, self.room.storage_key))
