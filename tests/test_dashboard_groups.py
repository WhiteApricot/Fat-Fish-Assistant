import asyncio
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

from fat_fish.communication.model import Account, ChatKind, Conversation, ProviderId
from fat_fish.communication.runtime import Connection
from fat_fish.core.identity import IdentityDirectory
from fat_fish.memory.dashboard_groups import dashboard_groups
from fat_fish.memory.gateway_runtime import GatewayMemory
from fat_fish.permissions.service import PermissionService


class DashboardGroupsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.ids = IdentityDirectory(Path(folder) / "identity.db")
        self.qq = ProviderId("qq", "main")
        self.owner = Account(self.qq, "101")
        self.ids.confirm_owner_challenge(self.owner, self.ids.issue_owner_challenge(self.owner))
        self.runtime = NS(identities=self.ids, permissions=PermissionService(self.ids), connections={})
        self.bridge = GatewayMemory(NS(communication=lambda: self.runtime))
        self.bridge.runtime = NS(ready=True, enabled=AsyncMock(return_value=True))
        self.client = NS(call_action=AsyncMock(side_effect=self.member))
        self.room = self.connect(self.qq, "900", "123", NS(get_client=lambda: self.client))

    def connect(self, address, bot, peer, adapter):
        provider = NS(address=address, bot=bot, context=NS(platform_instance=lambda: adapter),
                      healthy=AsyncMock(return_value=True))
        self.runtime.connections[address] = Connection(provider, enabled=True, state="running")
        room = Conversation(address, bot, ChatKind.GROUP, peer, peer)
        self.ids.set_room(self.owner, room, "mention")
        return room

    @staticmethod
    def member(action, **kwargs):
        return dict(group_id=kwargs["group_id"], user_id=kwargs["user_id"], role="member")

    async def test_qq_uses_current_bot_and_bound_owner_and_never_a_cached_grant(self):
        groups = await dashboard_groups(self.bridge)
        self.assertEqual(groups, ((self.bridge.scope(self.room, "unused"), "QQ 群 123"),))
        for call, user in zip(self.client.call_action.await_args_list, [900, 101], strict=True):
            self.assertEqual(call.args, ("get_group_member_info",))
            self.assertEqual(call.kwargs, dict(group_id=123, user_id=user, self_id=900, no_cache=True))
        for bad_user in (101, 900):
            self.client.call_action.side_effect = lambda action, **kw: (
                {} if kw["user_id"] == bad_user else self.member(action, **kw))
            self.assertEqual(await dashboard_groups(self.bridge), ())

    async def test_same_group_label_uses_number_without_exposing_instance(self):
        address = ProviderId("qq", "feiyu-onebot")
        other = self.connect(address, "901", "123", NS(get_client=lambda: self.client))
        # Simulate colliding verified scopes independently of the one-account policy.
        with patch("fat_fish.memory.dashboard_groups._candidates",
                   side_effect=[[(self.room, {"101"})], [(other, {"102"})]]):
            groups = await dashboard_groups(self.bridge)
        self.assertEqual(groups, (
            (self.bridge.scope(self.room, "unused"), "QQ 群 123"),
            (self.bridge.scope(other, "unused"), "QQ 群 123（2）"),
        ))

    async def test_no_owner_binding_disabled_memory_and_wrong_bot_do_not_probe(self):
        self.bridge.runtime.enabled.return_value = False
        self.assertEqual(await dashboard_groups(self.bridge), ())
        self.bridge.runtime.enabled.return_value = True
        self.runtime.connections[self.qq].provider.bot = "901"
        self.assertEqual(await dashboard_groups(self.bridge), ())
        self.connect(ProviderId("qq", "other"), "900", "123", NS(get_client=lambda: self.client))
        self.assertEqual(await dashboard_groups(self.bridge), ())
        self.client.call_action.assert_not_awaited()

    async def test_revocation_during_request_invalidates_results(self):
        self.bridge.runtime.enabled.side_effect = [True, False]
        self.assertEqual(await dashboard_groups(self.bridge), ())
        self.bridge.runtime.enabled.side_effect = None

        def revoke(action, **kwargs):
            if kwargs["user_id"] == 101:
                self.ids.set_room(self.owner, self.room, None)
                self.ids.set_room(self.owner, self.room, "open")
            return self.member(action, **kwargs)

        self.client.call_action.side_effect = revoke
        self.assertEqual(await dashboard_groups(self.bridge), ())

    async def test_timeout_and_connection_replacement_fail_closed(self):
        async def slow(*args, **kwargs):
            await asyncio.sleep(1)

        self.client.call_action.side_effect = slow
        with patch("fat_fish.memory.dashboard_groups._GROUP_TIMEOUT", .01):
            self.assertEqual(await dashboard_groups(self.bridge), ())

        def reconnect(action, **kw):
            self.runtime.connections[self.qq].start_attempts += 1
            return self.member(action, **kw)
        self.client.call_action.side_effect = reconnect
        self.assertEqual(await dashboard_groups(self.bridge), ())

    async def test_lark_requires_app_and_bound_open_id_in_same_chat(self):
        address = ProviderId("lark", "office")
        actor = Account(address, "ou_owner")
        self.ids.confirm(actor, self.ids.invite(self.owner, self.owner, actor))
        self.runtime.connections[self.qq].enabled = False
        api = NS(ais_in_chat=AsyncMock(), aget=AsyncMock())
        adapter = NS(bot_open_id="ou_bot", lark_api=NS(im=NS(v1=NS(chat_members=api))))
        room = self.connect(address, "ou_bot", "oc_chat", adapter)
        try:
            import lark_oapi.api.im.v1
        except ImportError:
            class Request:
                @classmethod
                def builder(cls):
                    return cls()

                def __getattr__(self, key):
                    def assign(value):
                        setattr(self, key, value)
                        return self
                    return assign

                def build(self):
                    return self

            module = NS(GetChatMembersRequest=Request, IsInChatChatMembersRequest=Request)
            self.enterContext(patch.dict(sys.modules, {"lark_oapi.api.im.v1": module}))

        def response(**data):
            return NS(success=lambda: True, data=NS(**data))

        api.ais_in_chat.return_value = response(is_in_chat=False)
        self.assertEqual(await dashboard_groups(self.bridge), ())
        api.aget.assert_not_awaited()
        api.ais_in_chat.return_value = response(is_in_chat=True)
        page = response(items=[NS(member_id="ou_owner", member_id_type="union_id")],
                        has_more=True, page_token="next")
        api.aget.side_effect = [page, page]
        self.assertEqual(await dashboard_groups(self.bridge), ())
        api.aget.side_effect = [page, response(items=[NS(member_id="ou_owner", member_id_type="open_id")])]
        groups = await dashboard_groups(self.bridge)
        self.assertEqual(groups, ((self.bridge.scope(room, "unused"), "飞书群 oc_chat"),))
        request = api.aget.await_args.args[0]
        self.assertEqual((request.chat_id, request.member_id_type, request.page_token), ("oc_chat", "open_id", "next"))
        self.ids.unlink(self.owner, actor)
        self.assertEqual(await dashboard_groups(self.bridge), ())
