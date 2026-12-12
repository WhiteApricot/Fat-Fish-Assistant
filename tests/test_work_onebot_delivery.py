"""Work quote and screenshot delivery at the native OneBot API boundary."""

from dataclasses import replace
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, call

from fat_fish.adapters.onebot_communication import OneBotCommunication
from fat_fish.communication.model import Account, ChatKind, Conversation, Media, NativeReplyReceipt, NotSubmitted
from fat_fish.communication.model import Outgoing, ProviderId
from fat_fish.work.approvals import ApprovalPreview
from fat_fish.work.context import WorkAgentReply, WorkGroupScreenshot


class WorkOneBotDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.address = ProviderId("qq", "test")
        self.actor = Account(self.address, "456")
        self.private = Conversation(self.address, "123", ChatKind.PRIVATE, self.actor.subject, "private")
        self.group = Conversation(self.address, "123", ChatKind.GROUP, "789", "group")
        self.native = AsyncMock()
        adapter = SimpleNamespace(get_client=lambda: SimpleNamespace(call_action=self.native))
        context = SimpleNamespace(private_dir=None, platform_instance=lambda: adapter)
        self.provider = OneBotCommunication(self.address, "123", context)
        self.provider.healthy = AsyncMock(return_value=True)
        self.provider.observe(self.private, "test:FriendMessage:private")
        self.provider.observe(self.group, "test:GroupMessage:group")
        self.summary = WorkAgentReply("【系统】任务已完成。", reply_to="-72", actor=self.actor)
        self.source = {"message_id": -72, "message_type": "private", "sender": {"user_id": 456}}
        self.text_segment = {"type": "text", "data": {"text": self.summary.text}}

    async def test_agent_result_quotes_exact_original_private_message(self):
        self.assertLessEqual(self.summary.requirements, self.provider.capabilities)
        self.native.side_effect = [self.source, {"message_id": 73}]
        reply = await self.provider.send_checked(self.private, self.summary, lambda: True)
        self.assertEqual(reply, NativeReplyReceipt("73", True))
        self.assertEqual(self.native.await_args_list, [
            call("get_msg", message_id=-72, self_id=123),
            call("send_private_msg", user_id=456, self_id=123, message=[
                {"type": "reply", "data": {"id": "-72"}}, self.text_segment,
            ]),
        ])

    async def test_worker_approval_uses_same_native_task_quote_and_verified_receipt(self):
        preview = ApprovalPreview("【系统】请确认操作。", reply_to="-72", actor=self.actor)
        self.native.side_effect = [self.source, {"message_id": 75}]
        result = await self.provider.send_checked(self.private, preview, lambda: True)
        self.assertEqual(NativeReplyReceipt("75", True), result)
        self.assertEqual([{"type": "reply", "data": {"id": "-72"}},
                          {"type": "text", "data": {"text": preview.text}}],
                         self.native.await_args.kwargs["message"])

    async def test_agent_result_wrong_actor_or_revoked_authorization_cannot_send(self):
        wrong_actor = replace(self.summary, actor=Account(self.address, "457"))
        with self.assertRaises(NotSubmitted):
            await self.provider.send_checked(self.private, wrong_actor, lambda: True)
        with self.assertRaises(NotSubmitted):
            await self.provider.send_checked(self.group, self.summary, lambda: True)
        self.native.assert_not_awaited()
        self.native.return_value = self.source
        with self.assertRaises(NotSubmitted):
            await self.provider.send_checked(self.private, self.summary, lambda: False)
        self.native.assert_awaited_once_with("get_msg", message_id=-72, self_id=123)

    async def test_unverified_or_missing_original_yields_plain_reply_without_source_payload(self):
        for unavailable in (None, TimeoutError(), {**self.source, "message_id": -71},
                            {**self.source, "message_type": "group"},
                            {**self.source, "sender": {"user_id": 457}}):
            with self.subTest(original=unavailable):
                if isinstance(unavailable, dict):
                    unavailable["message"] = "must not appear in result"
                self.native.reset_mock()
                self.native.side_effect = [unavailable, {"message_id": 73}]
                await self.provider.send_checked(self.private, self.summary, lambda: True)
                self.assertEqual(self.native.await_args_list, [
                    call("get_msg", message_id=-72, self_id=123),
                    call("send_private_msg", user_id=456, self_id=123, message=[self.text_segment]),
                ])

    async def test_recalled_original_yields_plain_reply_without_native_lookup(self):
        recalled = Mock(return_value=True)
        self.provider.retractions = SimpleNamespace(is_recalled=recalled)
        self.native.return_value = {"message_id": 73}
        await self.provider.send_checked(self.private, self.summary, lambda: True)
        recalled.assert_called_once_with(self.private, self.actor.subject, "-72")
        self.native.assert_awaited_once_with("send_private_msg", user_id=456, self_id=123,
                                             message=[self.text_segment])

    async def test_original_recalled_during_native_lookup_cannot_be_quoted(self):
        recalled = Mock(side_effect=[False, True])
        self.provider.retractions = SimpleNamespace(is_recalled=recalled)
        self.native.side_effect = [self.source, {"message_id": 73}]
        await self.provider.send_checked(self.private, self.summary, lambda: True)
        self.assertEqual(self.native.await_args_list, [
            call("get_msg", message_id=-72, self_id=123),
            call("send_private_msg", user_id=456, self_id=123, message=[self.text_segment]),
        ])

    async def test_shared_group_screenshot_rechecks_native_member_and_sends_only_one_image(self):
        with tempfile.TemporaryDirectory() as base:
            photo = Path(base) / "shared.png"
            photo.write_bytes(b"fixture")
            image = Media("image", str(photo), "image/png", photo.name)
            message = WorkGroupScreenshot("", (image,), actor=self.actor)
            membership = {"group_id": 789, "user_id": 456, "role": "member"}
            lookup = call("get_group_member_info", group_id=789, user_id=456, no_cache=True, self_id=123)

            with self.assertRaises(NotSubmitted):
                await self.provider.send_checked(self.group, Outgoing("", (image,)), lambda: True)
            self.native.assert_not_awaited()

            self.native.side_effect = [membership, {"message_id": 74}]
            await self.provider.send_checked(self.group, message, lambda: True)
            self.assertEqual(self.native.await_args_list, [
                lookup, call("send_group_msg", group_id=789, self_id=123,
                             message=[{"type": "image", "data": {"file": "base64://Zml4dHVyZQ=="}}]),
            ])

            self.native.reset_mock()
            self.native.side_effect = [{**membership, "group_id": 790}]
            with self.assertRaises((ValueError, NotSubmitted)):
                await self.provider.send_checked(self.group, message, lambda: True)
            self.assertEqual(self.native.await_args_list, [lookup])

            self.native.reset_mock()
            self.native.side_effect = [membership]
            with self.assertRaises(NotSubmitted):
                await self.provider.send_checked(self.group, message, lambda: False)
            self.assertEqual(self.native.await_args_list, [lookup])

    async def test_group_popup_verifies_quote_and_membership(self):
        from fat_fish.work.context import WorkGroupPopup

        self.provider.verify_work_group_member = AsyncMock(return_value=True)
        reply = WorkGroupPopup("选择了开始", reply_to="-72", actor=self.actor)
        for group_id in (789, 999):
            self.native.side_effect = [dict(self.source, message_type="group", group_id=group_id), {"message_id": 73}]
            await self.provider.send_checked(self.group, reply, lambda: True)
            self.assertEqual(self.native.await_args.args, ("send_group_msg",))
            self.assertEqual(self.native.await_args.kwargs["group_id"], 789)
            self.assertEqual(self.native.await_args.kwargs["message"][0]["type"], "reply" if group_id == 789 else "text")
        self.provider.verify_work_group_member.assert_awaited_with(self.actor, self.group)
