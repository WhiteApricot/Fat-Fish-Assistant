import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fat_fish.communication.model import Account, ChatKind, Conversation, ProviderId
from fat_fish.core.identity import Role
from fat_fish.gateway.platform_gateway import PlatformGateway
from fat_fish.gateway.publication_request import publication_request


class NaturalPublicationTests(unittest.IsolatedAsyncioTestCase):
    async def test_owner_drafts_and_revises_using_public_source_only(self):
        gateway = PlatformGateway(private=Path(self.enterContext(tempfile.TemporaryDirectory())))
        gateway._send_command_receipt = AsyncMock(return_value="submitted")
        provider = ProviderId("qq", "instance")
        sender = Account(provider, "owner")
        room = Conversation(provider, "bot", ChatKind.PRIVATE, "owner", "owner")
        owner = SimpleNamespace(role=Role.OWNER, principal_id="principal")
        runtime = SimpleNamespace(authorize=lambda _: owner)
        event = SimpleNamespace(unified_msg_origin="scope", get_extra=lambda *args: None)
        model = AsyncMock(side_effect=[SimpleNamespace(completion_text="这是第一版感想。"),
                                       SimpleNamespace(completion_text="第二版更简短。")])
        gateway.context = SimpleNamespace(get_using_provider_async=AsyncMock(
            return_value=SimpleNamespace(text_chat=model)))
        url = "https://www.bilibili.com/video/BV1Q541167Qg"
        quote = SimpleNamespace(conversation=room, sender=sender, reply_to="earlier-owner-message")
        quote_event = SimpleNamespace(get_extra=lambda name: {
            "_ffa_verified_own_quote": f"帮我读一下 {url} 并总结",
            "_ffa_quoted_context": "引用周围的聊天不应作为公开动态来源。",
        }.get(name))
        gateway._remember_bili_quote(quote_event, quote, owner)
        read = AsyncMock(return_value=json.dumps({
            "status": "partial", "authentication": "anonymous", "metadata": {"title": "公开视频"},
            "description": "公开简介", "coverage": "仅有简介", "comments": "do not include these",
        }))

        async def submit(text, event_id):
            message = SimpleNamespace(text=text, event_id=event_id, sender=sender, conversation=room, media=())
            return await gateway._natural_bili_publication(runtime, message, owner, event, publication_request(text),
                                                           lambda: True)

        with patch("fat_fish.gateway.platform_gateway.feature_enabled", return_value=True), patch(
                "fat_fish.integrations.bilibili_read.read_target", new=read):
            self.assertIsNone(await submit("发一条B站动态，说说你看刚刚的视频的感想", "original-event"))
            read.assert_awaited_once_with(url, public_only=True)
            request = model.await_args.kwargs
            self.assertEqual(request["contexts"], [])
            self.assertIsNone(request["func_tool"])
            self.assertIn("公开简介", request["prompt"])
            self.assertNotIn("do not include these", request["prompt"])
            self.assertIsNone(await submit("把这条动态改得更简短", "edit-event"))
        self.assertIn("第一版感想", model.await_args.kwargs["prompt"])
        preview = gateway._send_command_receipt.await_args.args[2]
        self.assertIn("第二版更简短", preview)
        self.assertIn("/confirm", preview)
        self.assertNotIn("original-event", preview)
        current = gateway.pending.peek((owner.principal_id, sender.storage_key), room.storage_key)
        self.assertEqual(current[2][:2], ("original-event", 2))
        self.assertIsNone(publication_request("不要发一条动态"))

    def test_only_a_verified_own_quote_in_current_private_scope_supplies_the_link(self):
        gateway = PlatformGateway(private=Path(self.enterContext(tempfile.TemporaryDirectory())))
        provider = ProviderId("lark", "instance")
        sender = Account(provider, "owner")
        room = Conversation(provider, "bot", ChatKind.PRIVATE, "owner", "owner")
        message = SimpleNamespace(conversation=room, sender=sender, reply_to="parent")
        owner = SimpleNamespace(role=Role.OWNER, principal_id="principal")
        fake = "帮我读一下 https://www.bilibili.com/video/BV1Q541167Qg/"
        unverified = SimpleNamespace(get_extra=lambda name: fake if name == "_ffa_quoted_context" else None)
        gateway._remember_bili_quote(unverified, message, owner)
        self.assertFalse(gateway._recent_bili_sources)
        verified = SimpleNamespace(get_extra=lambda name: fake if name == "_ffa_verified_own_quote" else None)
        gateway._remember_bili_quote(verified, message, owner)
        other = Conversation(provider, "bot", ChatKind.PRIVATE, "other-room", "other-peer")
        self.assertNotIn((owner.principal_id, sender.storage_key, other.storage_key), gateway._recent_bili_sources)
