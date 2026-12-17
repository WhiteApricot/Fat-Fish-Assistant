"""Delivery of daily-mode persona text after a verified management action."""
import unittest
from unittest.mock import AsyncMock, patch

import test_communication as fixture
from fat_fish.commands.usage_mode import set_mode
from fat_fish.persona.persona_reply import daily_reply_segments


class DailyReplyTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.VerifiedIdentityTests.asyncSetUp
    start_memory = fixture.VerifiedIdentityTests.start_memory

    def test_plain_lines_keep_punctuation_and_fenced_code(self):
        code = "```python\nx = 1\nprint(x)\n```"
        self.assertEqual(daily_reply_segments("好啊！这就来\n\n" + code + "\n完成啦"), ["好啊！这就来", code, "完成啦"])
        long = "甲" * 600 + "\n乙"
        self.assertEqual(daily_reply_segments(long), [long])

    async def test_group_lines_once_with_authorization_recheck(self):
        owner = fixture.Account(fixture.QQ, "31")
        self.ids.confirm_owner_challenge(owner, self.ids.issue_owner_challenge(owner))
        set_mode(self.gateway.path.parent, "daily")
        handler = AsyncMock(return_value="已执行测试写入")
        self.gateway.commands.register("sample", routes={"write": {1}}, help="/sample write",
                                       authorize=lambda _: True, handle=handler)

        for revoke in (False, True):
            event = fixture.NativeEvent(platform="aiocqhttp", instance=fixture.QQ.instance,
                                        sender=owner.subject, group="701", ident=f"daily-group-{revoke}",
                                        text="开启群长期记忆", parts=[fixture.At("900")])
            room = fixture.convert(event).conversation
            self.ids.set_room(owner, room, "mention")

            async def send(result):
                event.sent.append(result)
                if revoke:
                    self.ids.set_room(owner, room, None)

            event.send = send

            async def agent():
                turn = event.get_extra("_ffa_management_turn")
                result = await turn.call("sample", ["write"])
                self.assertEqual(result["delivery"], "persona_pending")
                self.assertEqual(result, await turn.call("sample", ["write"]))
                event.set_extra("_ffa_agent_finished", True)
                event.set_extra("_ffa_management_persona_text", "开启啦！记住了\n\n下次随时问我")
                await event.send(event.plain_result("这段不能重复发送"))

            with patch.object(self.gateway, "_record_command", wraps=self.gateway._record_command) as recorded:
                await self.gateway.run(event, agent)
                recorded.assert_called_once()
            self.assertEqual(event.sent, ["开启啦！记住了"] + ([] if revoke else ["下次随时问我"]))
        self.assertEqual(handler.await_count, 2)
