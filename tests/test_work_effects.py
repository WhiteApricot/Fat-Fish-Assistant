import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
from fat_fish.core.identity import Role
from fat_fish.permissions.service import Admission
from fat_fish.work.commands import DeferredWorkReceipt, describe, direct, handle
from fat_fish.work.delivery import deliver, deliver_progress
from fat_fish.work.protocol import frame
from fat_fish.work.security import TRUSTED_GROUP, Requester, authorize
from fat_fish.work.service import Origin, WorkService


class WorkEffectsTests(unittest.IsolatedAsyncioTestCase):
    def fixture(self, text, *, platform="qq", role=Role.OWNER, group=False):
        provider = ProviderId(platform, "test")
        actor = Account(provider, "user")
        room = Conversation(provider, "bot", ChatKind.GROUP if group else ChatKind.PRIVATE,
                            "group" if group else actor.subject, "thread")
        message = MessageEvent(room, actor, "test-event", 1, text)
        admission = Admission("principal", role, "all", trusted_room=group,
                              trusted_room_revision="one" if group else None)
        native = SimpleNamespace(bot="bot", verify_work_group_member=AsyncMock(return_value=True))
        runtime = SimpleNamespace(
            connections={provider: SimpleNamespace(provider=native, enabled=True)},
            authorize=lambda _message: admission,
            permissions=SimpleNamespace(conversation=lambda *_args, **_kwargs: admission),
            identities=SimpleNamespace(authorization_revision=lambda: 1),
        )
        submit = AsyncMock(side_effect=lambda requester, source, action, params, origin, **_: {
            "id": "test-task", "action": action, "params": json.dumps(params),
        })
        return SimpleNamespace(submit=submit, progress_event=True), runtime, message, admission

    def test_slash_preserves_quoted_messages_and_style_and_natural_accepts_structured_args(self):
        source = ('/work effect danmaku --text "第一 条" --text "第二条！" --speed 180 '
                  '--font "微软雅黑" --size 36 --color "#222222" --border "#000000"')
        action, params = direct(source.split()[1:], command_text=source)
        self.assertEqual(action, "effect.play")
        self.assertEqual(params, {"effect": "danmaku", "texts": ["第一 条", "第二条！"], "speed": 180,
                                  "font": "微软雅黑", "size": 36, "color": "#222222", "border": "#000000"})
        self.assertEqual(direct(["effect", "floating", '{"texts":["原样 内容"],"position":"bottom-right"}'])[1],
                         {"effect": "floating", "texts": ["原样 内容"], "position": "bottom-right"})
        options = '{"theme":"周末","count":12}'
        expected = {"effect": "danmaku", "theme": "周末", "count": 12, "target": "primary"}
        for tokens in (["primary", options], [options, "群主电脑主屏"]):
            self.assertEqual(direct(["effect", "danmaku", *tokens], natural=True)[1], expected)
        with self.assertRaisesRegex(ValueError, "Invalid effect options"):
            direct(["effect", "danmaku", "primary", '{"theme":"周末","target":"all"}'], natural=True)
        for opts in ('--text "订单" --theme "主题"', '--text "文字" --speed 721',
                     '--text "文字" --color "blue"', '--text "文字" --size 001',
                     '--text "文字" --title "不是弹窗"'):
            with self.subTest(opts=opts), self.assertRaises(ValueError):
                direct(["effect"], command_text=f"/work effect danmaku {opts}")

    @patch("fat_fish.commands.contextual_intent.classify_scoped_intent", new_callable=AsyncMock)
    async def test_danmaku_accepts_forty_lines_and_binds_the_current_requested_count(self, classify):
        classify.side_effect = [(40, "周末"), (40, "周末"), *((v, None) for v in (10, 10, 1, 41, 100, 1040))]
        texts = [f"周末快乐 {index}" for index in range(40)]
        for count, effect in ((40, "danmaku"), (5, "floating")):
            args = ["effect", effect, json.dumps({"texts": texts[:count]})]
            self.assertEqual(direct(args)[1]["texts"], texts[:count])
        for lines, effect in ((texts + ["多一条"], "danmaku"), (texts[:6], "floating")):
            with self.subTest(effect=effect), self.assertRaises(ValueError):
                direct(["effect", effect, json.dumps({"texts": lines})])

        text = "以周末为主题写四十条弹幕发在群主电脑屏幕上"
        service, runtime, message, admission = self.fixture(text, role=Role.MEMBER, group=True)
        generate = AsyncMock(return_value=json.dumps(texts))
        for proposal in ({"theme": "周末", "count": 3}, {"texts": texts[:4]}):
            answer = await handle(service, runtime, message, admission,
                                  ["effect", "danmaku", json.dumps(proposal)], natural=True,
                                  original_text=text, effect_generate=generate)
            self.assertIsInstance(answer, DeferredWorkReceipt)
            self.assertEqual(service.submit.await_args.args[3], {"effect": "danmaku", "texts": texts})
        self.assertEqual([("周末", 40), ("周末", 40)], [call.args for call in generate.await_args_list])

        service.submit.reset_mock()
        generate.reset_mock()
        for wording, expected in (("再来十条", "你要求 10 条"), ("十条弹幕在主屏上", "你要求 10 条"),
                                  ("发一条弹幕", "你要求 1 条"),
                                  ("写四十一条弹幕", "1 到 40 条"), ("写一百条弹幕", "1 到 40 条"),
                                  ("发1040条弹幕", "1 到 40 条")):
            response = await handle(service, runtime, message, admission,
                                    ["effect", "danmaku", json.dumps({"texts": texts[:4]})], natural=True,
                                    original_text=wording, effect_generate=generate)
            self.assertIn(expected, response)
        service.submit.assert_not_awaited()
        generate.assert_not_awaited()

    async def test_popup_uses_current_native_display_name_on_each_platform(self):
        for platform in ("qq", "lark"):
            with self.subTest(platform=platform):
                text = '/work effect popup --text "实验结束了"'
                service, runtime, message, admission = self.fixture(text, platform=platform)
                response = await handle(service, runtime, message, admission, text.split()[1:],
                                        event=SimpleNamespace(get_sender_name=lambda: "发件人小林"))
                self.assertIsInstance(response, DeferredWorkReceipt)
                self.assertEqual(service.submit.await_args.args[3],
                                 {"effect": "popup", "texts": ["实验结束了"], "title": "来自发件人小林的消息"})

    async def test_trusted_group_theme_keeps_scope_and_batches_three_lines(self):
        text = '/work effect floating --theme "实验室打烊" --position center'
        service, runtime, message, admission = self.fixture(text, role=Role.VISITOR, group=True)
        generate = AsyncMock(return_value='["收好试剂","关灯啦","明天见"]')
        await handle(service, runtime, message, admission, text.split()[1:], effect_generate=generate)
        generate.assert_awaited_once_with("实验室打烊", 3)
        service.submit.assert_awaited_once()
        requester, source, action, params, origin = service.submit.await_args.args
        self.assertEqual((requester.role, requester.worker_role), (TRUSTED_GROUP, "global_admin"))
        self.assertEqual(origin.peer, "group")
        self.assertEqual(params, {"effect": "floating", "position": "center",
                                  "texts": ["收好试剂", "关灯啦", "明天见"]})
        verify = runtime.connections[message.conversation.provider].provider.verify_work_group_member
        verify.reset_mock(return_value=True)
        verify.return_value = False
        service.submit.reset_mock()
        generate.reset_mock()
        with self.assertRaises(PermissionError):
            await handle(service, runtime, message, admission, text.split()[1:], effect_generate=generate)
        generate.assert_not_awaited()
        service.submit.assert_not_awaited()

    def test_roles_and_first_frame_receipt(self):
        params = {"effect": "popup", "texts": ["你好"]}
        for role in ("global_admin", TRUSTED_GROUP):
            requester = Requester("person", "actor", "room", role)
            self.assertEqual(authorize(requester, "effect.play", params), params)
            with self.assertRaises(PermissionError):
                authorize(requester, "effect.play", dict(params, target="all"))
        with self.assertRaises(PermissionError):
            authorize(Requester("person", "actor", "room", "member"), "effect.play", params)
        row = {"id": "test-task", "action": "effect.play", "role": "owner", "state": "succeeded",
               "result": '{"disposition":"started","effect":"hearts"}'}
        self.assertEqual(describe(row, details=True), "电脑已开始显示爱心动画。")

    def test_floating_explicit_linebreak_survives_natural_json_and_slash_text(self):
        options = {"texts": ["第一行\n\n第二行", "长" * 100], "position": "top-left"}
        args = ["effect", "floating", json.dumps(options, ensure_ascii=False)]
        self.assertEqual(direct(args, natural=True)[1], {"effect": "floating", **options})
        slash = '/work effect floating --text "第一行\r\n第二行"'
        self.assertEqual(direct(slash.split()[1:], command_text=slash)[1]["texts"], ["第一行\n第二行"])
        for effect in ("danmaku", "popup"):
            with self.assertRaises(ValueError):
                direct(["effect", effect, json.dumps({"texts": ["第一行\n第二行"]})], natural=True)

    async def test_interactive_popup_options_and_group_private_gate(self):
        text = ('/work effect popup --text "现在开始吗？" --button "开始" --button "稍后" '
                '--width 440 --height 240 --position bottom-right')
        expected = {"effect": "popup", "texts": ["现在开始吗？"], "buttons": ["开始", "稍后"],
                    "width": 440, "height": 240, "position": "bottom-right"}
        self.assertEqual(expected, direct(text.split()[1:], command_text=text)[1])
        self.assertEqual(expected, direct(["effect", "popup", json.dumps({
            key: value for key, value in expected.items() if key != "effect"
        })])[1])
        for invalid in ("--button 开始", "--button 三 --button 四 --button 五", "--width 100"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                direct(["effect"], command_text=text + " " + invalid)
        service, runtime, message, admission = self.fixture(text, role=Role.VISITOR, group=True)
        await handle(service, runtime, message, admission, text.split()[1:])
        service.submit.assert_awaited_once()
        self.assertEqual(service.submit.await_args.args[3]["buttons"], ["开始", "稍后"])

    async def test_interactive_popup_sends_start_then_verified_selection_to_original_private_admin(self):
        for platform in ("qq", "lark"):
            with self.subTest(platform=platform), TemporaryDirectory() as state:
                _, runtime, message, admission = self.fixture("popup", platform=platform, role=Role.ADMIN)
                actor, room = message.sender, message.conversation
                sent = {}
                active = admission

                async def send(account, target, outgoing, op, *, proactive, recheck):
                    self.assertEqual((actor, room), (account, target))
                    self.assertTrue(proactive and recheck())
                    if op in sent:
                        return False
                    sent[op] = outgoing.text
                    return True

                runtime.send = send
                runtime.permissions.conversation = lambda *_: active
                notify = AsyncMock()
                service = WorkService(Path(state), {"worker_id": "pc", "token_sha256": "0" * 64}, event=notify)
                link = SimpleNamespace(worker_id="pc", capabilities={"effect.play"}, send=AsyncMock())
                service.transport.link = link
                requester = Requester.from_admission(admission, message)
                args = {"effect": "popup", "texts": ["现在开始吗？"], "buttons": ["开始", "稍后"], "seconds": 120}
                row = await service.submit(requester, message.event_id, "effect.play", args, Origin.from_message(message))
                self.assertEqual(128, link.send.await_args.kwargs["limits"]["timeout_seconds"])
                task = row["id"]
                await service.receive(link, frame("task.event", task_id=task, seq=1,
                                                  state="running", result={"disposition": "started", "effect": "popup"}))
                await asyncio.gather(*service.callbacks)
                await deliver(service, runtime, task)
                notify.assert_awaited_once_with(task)
                await deliver_progress(service, runtime, task)
                self.assertEqual(["【系统】电脑已开始显示弹窗。"], list(sent.values()))
                await service.receive(link, frame("task.event", task_id=task, seq=2, state="succeeded", result={
                    "disposition": "selected", "effect": "popup", "button_index": 2, "button_label": "不可信输入",
                }))
                await asyncio.gather(*service.callbacks)
                self.assertEqual(notify.await_count, 2)
                active = None
                with self.assertRaises(PermissionError):
                    await deliver(service, runtime, task)
                self.assertEqual(1, len(sent))
                active = admission
                await deliver(service, runtime, task)
                await deliver(service, runtime, task)
                self.assertEqual(["【系统】电脑已开始显示弹窗。", "【系统】弹窗已选择「稍后」。"], list(sent.values()))
