from pathlib import Path
from types import SimpleNamespace
import asyncio
import json
import tempfile
import unittest

from fat_fish.communication.model import NotSubmitted
from fat_fish.external_platform.xhs_chat import XhsChatStore
from fat_fish.external_platform.xhs_chat_transport import (
    XhsChatProvider, extract_message_text, parse_chat_summary,
)


class XhsChatStoreTests(unittest.TestCase):
    def setUp(self):
        self.bot = "a" * 24
        self.peer = "b" * 24
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = XhsChatStore(Path(self.tmp.name) / "xhs-chat.sqlite3", self.bot)

    def test_settings_and_access(self):
        self.assertFalse(self.store.settings().enabled)
        cfg = self.store.update_settings(enabled=True, mode="auto", grade="C")
        self.assertTrue(cfg.enabled)
        self.assertEqual(cfg.mode, "auto")
        self.assertEqual(cfg.grade, "C")
        self.assertEqual(self.store.get_access(self.peer), "default")
        self.assertEqual(self.store.set_access(self.peer, "allow"), "allow")
        self.assertEqual(self.store.get_access(self.peer), "allow")

    def test_bind_challenge_verify_and_unlink(self):
        code, _ = self.store.create_invite("owner-1", self.peer)
        self.assertIsNone(self.store.verify_link(self.peer, "WRONG"))
        self.assertEqual(self.store.verify_link(self.peer, code), "owner-1")
        self.assertEqual(len(self.store.bindings("owner-1")), 1)
        self.assertTrue(self.store.unlink("owner-1"))
        self.assertEqual(self.store.bindings("owner-1"), [])

    def test_group_rules(self):
        rule = self.store.set_group_rule("g-123", allowed=True, mode="mention", memory=True, summary=False)
        self.assertTrue(rule.allowed)
        self.assertEqual(rule.mode, "mention")
        self.assertTrue(rule.memory)
        self.assertEqual(len(self.store.list_groups()), 1)

    def test_apply_messages_baseline_and_dedup(self):
        first = self.store.apply_messages("private", self.peer, [
            {"id": "m1", "store_id": 10, "sender_id": self.peer, "content": "old"},
        ])
        self.assertEqual(first, [])
        second = self.store.apply_messages("private", self.peer, [
            {"id": "m1", "store_id": 10, "sender_id": self.peer, "content": "old"},
            {"id": "m2", "store_id": 11, "sender_id": self.bot, "content": "self"},
            {"id": "m3", "store_id": 12, "sender_id": self.peer, "content": "revoked", "revoked": True},
            {"id": "m4", "store_id": 13, "sender_id": self.peer, "content": "hello"},
        ])
        self.assertEqual([m["id"] for m in second], ["m4"])

    def test_parse_chat_summary(self):
        rows = parse_chat_summary({"data": {"chats": [
            {"chat_user_id": self.peer, "max_store_id": 42, "last_msg_time": 100, "last_msg_content": "hi"},
            {"invalid": True},
        ]}})
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["conv_id"], self.peer)
        self.assertEqual(rows[0]["max_store_id"], 42)

    def test_is_dm_allowed_rules(self):
        self.assertFalse(self.store.is_dm_allowed(self.peer))
        code, _ = self.store.create_invite("owner-1", self.peer)
        self.store.verify_link(self.peer, code)
        self.assertTrue(self.store.is_dm_allowed(self.peer))
        self.store.set_access(self.peer, "deny")
        self.assertFalse(self.store.is_dm_allowed(self.peer))
        self.store.set_access(self.peer, "allow")
        self.assertTrue(self.store.is_dm_allowed(self.peer))

    def test_extract_message_text(self):
        self.assertEqual(extract_message_text({"content": "hello"}), "hello")
        self.assertEqual(extract_message_text({"content": json.dumps({"text": "hi json"})}), "hi json")
        self.assertEqual(extract_message_text({"content": json.dumps({"foo": "bar"})}), "")
        self.assertEqual(extract_message_text({"content": ""}), "")

    def test_send_checked_fail_closed(self):
        async def allow():
            return True

        provider = XhsChatProvider(None, allow, Path(self.tmp.name), self.bot)
        target = SimpleNamespace(conversation_id=self.peer, user_id=self.peer)
        msg = SimpleNamespace(text="hello")
        with self.assertRaises(NotSubmitted):
            asyncio.run(provider.send_checked(target, msg, allow))
        provider.store.update_settings(enabled=True)
        with self.assertRaises(NotSubmitted):
            asyncio.run(provider.send_checked(target, msg, allow))

    def test_xhs_provider_address_and_adapter_registration_fields(self):
        async def allow():
            return True

        provider = XhsChatProvider(None, allow, Path(self.tmp.name), self.bot)
        self.assertEqual(provider.address.platform, "xhs")
        self.assertEqual(provider.address.instance, "xhs")
        self.assertEqual(provider.bot, self.bot)
        self.assertFalse(provider.requires_native_access)
        self.assertTrue(provider.verification_capabilities)
        from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
        addr = ProviderId("xhs", "xhs")
        ev = MessageEvent(
            conversation=Conversation(addr, self.bot, ChatKind.PRIVATE, self.peer, "dm"),
            sender=Account(addr, self.peer),
            message_id="m-verify",
            timestamp=100.0,
            text="hi",
        )
        self.assertIsNone(asyncio.run(provider.verify_account(ev)))
        provider.store.set_access(self.peer, "allow")
        self.assertEqual(asyncio.run(provider.verify_account(ev)), ev.sender)

    def test_parse_chat_summary_following_and_refresh_native_access(self):
        import time
        rows = parse_chat_summary({"data": {"chats": [
            {"chat_user_id": self.peer, "max_store_id": 1, "info": {"follow_status": "BOTH", "is_friend": True}},
            {"chat_user_id": "c" * 24, "max_store_id": 2, "info": {"follow_status": "FOLLOWED", "is_friend": False}},
            {"chat_user_id": "d" * 24, "max_store_id": 3, "info": {"follow_status": "BOTH", "is_block": True}},
        ]}})
        self.assertTrue(rows[0]["is_following"])
        self.assertFalse(rows[1]["is_following"])
        self.assertFalse(rows[2]["is_following"])

        async def allow():
            return True

        from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
        provider = XhsChatProvider(None, allow, Path(self.tmp.name), self.bot)
        addr = ProviderId("xhs", "xhs")
        conv = Conversation(addr, self.bot, ChatKind.PRIVATE, self.peer, "dm")
        msg = MessageEvent(conversation=conv, sender=Account(addr, self.peer), message_id="m-follow", timestamp=100.0, text="hi")
        link_msg = MessageEvent(conversation=conv, sender=Account(addr, self.peer), message_id="m-link", timestamp=100.0, text="/link abc")

        self.assertEqual(asyncio.run(provider.verify_account(link_msg)), link_msg.sender)

        calls = []
        class FakeIdentities:
            def set_native_access(self, account, room, *, allowed):
                calls.append(("set", account.subject, allowed))
            def admit_native_member(self, account, room):
                calls.append(("admit", account.subject))

        fake_id = FakeIdentities()
        self.assertIsNone(asyncio.run(provider.refresh_native_access(None, msg, fake_id)))
        self.assertEqual(calls, [])

        provider._following_cache[self.peer] = (time.monotonic(), True)
        self.assertTrue(asyncio.run(provider.refresh_native_access(None, msg, fake_id)))
        self.assertEqual(calls, [("set", self.peer, True), ("admit", self.peer)])

        calls.clear()
        provider.store.set_access(self.peer, "deny")
        self.assertFalse(asyncio.run(provider.refresh_native_access(None, msg, fake_id)))
        self.assertEqual(calls, [("set", self.peer, False)])

    def test_xhs_astrbot_native_event_fenced_send_and_verify(self):
        import sys
        import types
        from unittest.mock import patch
        from fat_fish.adapters.xhs_astrbot_native import create_chat_event
        from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId

        class FakeAstrMessageEvent:
            def __init__(self, text, payload, meta, session_id):
                self._text = text
                self._payload = payload
                self._meta = meta
                self._session_id = session_id
                self._extras = {}

            def get_platform_name(self):
                return self._meta.name

            def get_sender_id(self):
                return self._payload.sender.user_id

            def set_extra(self, k, v):
                self._extras[k] = v

            def get_extra(self, k, default=None):
                return self._extras.get(k, default)

        class FakeMeta:
            def __init__(self, name, description, id, **kwargs):
                self.name = name
                self.id = id

        fake_modules = {
            "astrbot": types.ModuleType("astrbot"),
            "astrbot.api": types.ModuleType("astrbot.api"),
            "astrbot.api.message_components": types.SimpleNamespace(
                At=lambda qq: ("at", qq),
                Plain=lambda t: ("plain", t),
                Image=types.SimpleNamespace(fromURL=lambda u: ("image", u)),
                Record=types.SimpleNamespace(fromURL=lambda u: ("record", u)),
                Reply=lambda id, chain=None, sender_id=None, message_str="": ("reply", id, sender_id, message_str),
            ),
            "astrbot.core": types.ModuleType("astrbot.core"),
            "astrbot.core.platform": types.ModuleType("astrbot.core.platform"),
            "astrbot.core.platform.astr_message_event": types.SimpleNamespace(AstrMessageEvent=FakeAstrMessageEvent),
            "astrbot.core.platform.astrbot_message": types.SimpleNamespace(
                AstrBotMessage=lambda: SimpleNamespace(),
                MessageMember=lambda uid: SimpleNamespace(user_id=uid),
            ),
            "astrbot.core.platform.message_type": types.SimpleNamespace(
                MessageType=SimpleNamespace(FRIEND_MESSAGE="friend"),
            ),
            "astrbot.core.platform.platform_metadata": types.SimpleNamespace(PlatformMetadata=FakeMeta),
        }

        sent = []

        class FakeProvider:
            async def send_text(self, conv_id, text, *, kind="private"):
                sent.append((conv_id, text, kind))
                return {"conv_id": conv_id, "store_id": 99, "cleared": True, "verified": True}

        addr = ProviderId("xhs", "xhs")
        msg = MessageEvent(
            conversation=Conversation(addr, self.bot, ChatKind.PRIVATE, self.peer, "dm"),
            sender=Account(addr, self.peer),
            message_id="msg-1",
            timestamp=100.0,
            text="你好",
        )
        completion = SimpleNamespace(done=lambda: False)
        with patch.dict(sys.modules, fake_modules):
            event = create_chat_event(
                msg, FakeProvider(), completion,
                note_link="https://www.xiaohongshu.com/explore/" + "c" * 24,
                note_title="标题测试",
                image_urls=("https://sns-webpic-qc.xhscdn.com/test.jpg",),
                voice_url="https://msg-video.xhscdn.com/voice.aac",
            )
        self.assertEqual(event.get_platform_name(), "xhs")
        self.assertEqual(event.get_sender_id(), self.peer)
        self.assertIsNone(event.get_extra("_ffa_single_native_reply"))
        self.assertEqual(event.get_extra("_ffa_qq_xhs_card_link"), "https://www.xiaohongshu.com/explore/" + "c" * 24)
        self.assertEqual(event.get_extra("_ffa_xhs_card_title"), "标题测试")
        self.assertEqual(event._payload.message, [
            ("plain", "你好"),
            ("image", "https://sns-webpic-qc.xhscdn.com/test.jpg"),
            ("record", "https://msg-video.xhscdn.com/voice.aac"),
        ])
        self.assertIs(event.get_extra("_ffa_native_completion"), completion)

        async def run_check():
            self.assertFalse(await event.send(SimpleNamespace(get_plain_text=lambda: "bypass")))
            self.assertEqual(sent, [])

            async def allowed(preflight=False):
                return True

            sleeps = []

            async def fake_sleep(delay):
                sleeps.append(delay)

            class Plain:
                def __init__(self, text):
                    self.text = text

            chain_result = SimpleNamespace(
                chain=[Plain("你好呀"), Plain("第二条")],
                get_plain_text=lambda: "你好呀 第二条",
            )
            with patch("fat_fish.adapters.xhs_astrbot_native.asyncio.sleep", side_effect=fake_sleep):
                receipt = await event.fenced_send(chain_result, allowed)
            self.assertEqual(sent, [(self.peer, "你好呀", "private"), (self.peer, "第二条", "private")])
            self.assertEqual(len(sleeps), 1)
            self.assertGreaterEqual(sleeps[0], 1.0)
            self.assertLessEqual(sleeps[0], 2.0)
            self.assertTrue(receipt.verified)
            self.assertTrue(await event.verify_fenced_reply(receipt))

        asyncio.run(run_check())

    def test_xhs_group_event_history_matcher_and_mentions(self):
        import sys
        import types
        from unittest.mock import patch
        from fat_fish.adapters.xhs_astrbot_native import create_chat_event
        from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
        from fat_fish.external_platform.xhs_chat_transport import extract_message_payload, history_response

        self.assertTrue(history_response(SimpleNamespace(
            url="https://edith.xiaohongshu.com/api/im/web/messages/history?a=1", ok=True
        )))
        self.assertTrue(history_response(SimpleNamespace(
            url="https://edith.xiaohongshu.com/api/im/web/red/group/messages/history?a=1", ok=True
        )))
        self.assertFalse(history_response(SimpleNamespace(
            url="https://evil.example/api/im/web/red/group/messages/history", ok=True
        )))

        p_mention = extract_message_payload({
            "content": json.dumps({"content_type": 1, "content": "@肥鱼 你好呀"}),
            "at_user_ids": ["1" * 24],
        }, bot_id=self.bot)
        self.assertEqual(p_mention["mentions"], ("1" * 24, self.bot))
        self.assertEqual(p_mention["text"], "你好呀")

        p_atme = extract_message_payload({
            "content": json.dumps({"content_type": 1, "content": "@小肥鱼 /whitelist add"}),
            "command": json.dumps({
                "type": "AtMe",
                "info": json.dumps({
                    "types": 1,
                    "atUsers": [{"userId": self.bot, "userName": "小肥鱼 "}],
                }),
            }),
        }, bot_id=self.bot)
        self.assertEqual(p_atme["mentions"], (self.bot,))
        self.assertEqual(p_atme["text"], "/whitelist add")

        class FakeAstrMessageEvent:
            def __init__(self, text, payload, meta, session_id):
                self._payload = payload
                self._meta = meta
                self._extras = {}

            def set_extra(self, k, v):
                self._extras[k] = v

        fake_modules = {
            "astrbot": types.ModuleType("astrbot"),
            "astrbot.api": types.ModuleType("astrbot.api"),
            "astrbot.api.message_components": types.SimpleNamespace(
                At=lambda qq: ("at", qq),
                Plain=lambda t: ("plain", t),
                Image=types.SimpleNamespace(fromURL=lambda u: ("image", u)),
                Record=types.SimpleNamespace(fromURL=lambda u: ("record", u)),
                Reply=lambda id, chain=None, sender_id=None, message_str="": ("reply", id),
            ),
            "astrbot.core": types.ModuleType("astrbot.core"),
            "astrbot.core.platform": types.ModuleType("astrbot.core.platform"),
            "astrbot.core.platform.astr_message_event": types.SimpleNamespace(AstrMessageEvent=FakeAstrMessageEvent),
            "astrbot.core.platform.astrbot_message": types.SimpleNamespace(
                AstrBotMessage=lambda: SimpleNamespace(),
                MessageMember=lambda uid: SimpleNamespace(user_id=uid),
            ),
            "astrbot.core.platform.message_type": types.SimpleNamespace(
                MessageType=SimpleNamespace(FRIEND_MESSAGE="friend", GROUP_MESSAGE="group"),
            ),
            "astrbot.core.platform.platform_metadata": types.SimpleNamespace(
                PlatformMetadata=lambda name, desc, id, **kw: SimpleNamespace(name=name, id=id),
            ),
        }

        sent = []
        class FakeProvider:
            async def send_text(self, conv_id, text, *, kind="private"):
                sent.append((conv_id, text, kind))
                return {"conv_id": conv_id, "store_id": 77, "cleared": True, "verified": True}

        addr = ProviderId("xhs", "xhs")
        msg = MessageEvent(
            conversation=Conversation(addr, self.bot, ChatKind.GROUP, "138250629201253710", "138250629201253710"),
            sender=Account(addr, self.peer),
            message_id="grp-1",
            timestamp=100.0,
            text="@肥鱼 你好",
            mentions=(self.bot,),
        )
        with patch.dict(sys.modules, fake_modules):
            event = create_chat_event(msg, FakeProvider(), SimpleNamespace(done=lambda: False))
        self.assertEqual(event._payload.type, "group")
        self.assertEqual(event._payload.group_id, "138250629201253710")
        self.assertEqual(event._payload.message[0], ("at", self.bot))

        async def run_grp():
            async def allowed(preflight=False):
                return True
            class Plain:
                def __init__(self, t): self.text = t
            receipt = await event.fenced_send(SimpleNamespace(chain=[Plain("群里好呀")]), allowed)
            self.assertTrue(receipt.verified)
            self.assertEqual(sent, [("138250629201253710", "群里好呀", "group")])

        asyncio.run(run_grp())

    def test_extract_message_payload_nested_media_and_note_share(self):
        from fat_fish.external_platform.xhs_chat_transport import extract_message_payload

        p_text = extract_message_payload({"content": json.dumps({"content_type": 1, "content": "哈喽"})})
        self.assertEqual(p_text["text"], "哈喽")
        self.assertIsNone(p_text["note_link"])
        self.assertEqual(p_text["image_urls"], ())

        nid = "e" * 24
        p_note = extract_message_payload({"content": json.dumps({
            "content_type": 4,
            "content": json.dumps({"note_id": nid, "xsec_token": "tok123", "title": "测试笔记"}),
        })})
        self.assertEqual(p_note["note_link"], f"https://www.xiaohongshu.com/explore/{nid}?xsec_token=tok123")
        self.assertIn("测试笔记", p_note["text"])

        p_img = extract_message_payload({"content": json.dumps({
            "content_type": 2,
            "content": json.dumps({"image_url": "https://sns-webpic-qc.xhscdn.com/a.jpg"}),
        })})
        self.assertEqual(p_img["image_urls"], ("https://sns-webpic-qc.xhscdn.com/a.jpg",))

        p_img_missing = extract_message_payload({"content": json.dumps({"content_type": 2, "content": ""})})
        self.assertIn("图片消息", p_img_missing["text"])

        p_real_share = extract_message_payload({"content": json.dumps({
            "content_type": 3,
            "content": json.dumps({
                "type": "note",
                "id": nid,
                "link": f"xhsdiscover://item/{nid}?xsec_token=tok999",
                "title": "Borderline的人生",
            }),
        })})
        self.assertEqual(p_real_share["note_link"], f"https://www.xiaohongshu.com/explore/{nid}?xsec_token=tok999")
        self.assertIn("Borderline的人生", p_real_share["text"])
        self.assertNotIn("语音", p_real_share["text"])

        p_img_link = extract_message_payload({"content": json.dumps({
            "content_type": 2,
            "content": json.dumps({"link": "https://msg-img.xhscdn.com/cat.jpg"}),
        })})
        self.assertEqual(p_img_link["image_urls"], ("https://msg-img.xhscdn.com/cat.jpg",))

        history_by_id = {
            "r0": {
                "id": "r0",
                "store_id": 10,
                "sender_id": self.peer,
                "content": json.dumps({"content_type": 1, "content": "前面聊到的上下文"}),
            },
            "r2": {
                "id": "r2",
                "store_id": 11,
                "sender_id": self.bot,
                "content": json.dumps({"content_type": 1, "content": "复述我引用的这条消息"}),
                "ref_message": {
                    "id": "r1",
                    "sender_id": self.peer,
                    "content": json.dumps({"content_type": 1, "content": "最初问题"}),
                },
            },
            "r3": {
                "id": "r3",
                "store_id": 12,
                "sender_id": self.peer,
                "content": json.dumps({"content_type": 1, "content": "紧接着说的那句"}),
            },
        }
        p_ref = extract_message_payload({
            "sender_id": self.peer,
            "receiver_id": self.bot,
            "content": json.dumps({"content_type": 1, "content": "追问"}),
            "ref_message": {
                "id": "r2",
                "sender_id": self.bot,
                "content": json.dumps({"content_type": 1, "content": "复述我引用的这条消息"}),
            },
        }, history_by_id=history_by_id)
        self.assertEqual(p_ref["reply_to"], "r2")
        self.assertEqual(p_ref["quoted_sender"], self.bot)
        self.assertIn("直接引用：复述我引用的这条消息", p_ref["quote_text"])
        self.assertIn("第2层更早引用：最初问题", p_ref["quote_text"])
        self.assertIn("引用消息附近上下文：", p_ref["quote_text"])
        self.assertIn("前面聊到的上下文", p_ref["quote_text"])
        self.assertIn("紧接着说的那句", p_ref["quote_text"])

        p_voice9 = extract_message_payload({"content": json.dumps({
            "content_type": 9,
            "content": json.dumps({"voiceFileId": "vf1", "duration": 4, "link": "https://msg-video.xhscdn.com/v.aac"}),
        })})
        self.assertEqual(p_voice9["voice_url"], "https://msg-video.xhscdn.com/v.aac")
        self.assertEqual(p_voice9["text"], "[语音消息]")

        p_voice = extract_message_payload({"content": json.dumps({
            "content_type": 4,
            "content": json.dumps({"type": "voice", "audio_url": "https://example.com/a.mp3"}),
        })})
        self.assertIn("语音消息", p_voice["text"])

        p_rich = extract_message_payload({"content": json.dumps({
            "content_type": 4,
            "content": json.dumps({"content": "对方发来一张卡片", "notUnreadCount": False}),
        })})
        self.assertEqual(p_rich["text"], "对方发来一张卡片")

    def test_group_whitelist_command_uses_fenced_send(self):
        from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
        from fat_fish.core.identity import Role
        from fat_fish.gateway.platform_gateway import PlatformGateway

        addr = ProviderId("xhs", "xhs")
        room = Conversation(addr, self.bot, ChatKind.GROUP, "138250629201253710", "room")
        sender = Account(addr, self.peer)
        msg = MessageEvent(
            conversation=room, sender=sender, message_id="wl-1", timestamp=100.0,
            text="/whitelist add", mentions=(self.bot,),
        )
        sent_fenced = []
        sent_plain = []
        recorded = []

        class FakeEvent:
            def stop_event(self):
                pass

            def plain_result(self, text):
                return text

            async def send(self, result):
                sent_plain.append(result)
                return False

            async def fenced_send(self, result, allowed):
                self.allowed_ok = await allowed(preflight=True)
                sent_fenced.append(result)
                return SimpleNamespace(verified=True)

        class FakeRuntime:
            def __init__(self):
                self.identities = SimpleNamespace(
                    resolve_principal=lambda acc: ("owner-1", Role.OWNER),
                    is_room_blocked=lambda r, acc: False,
                )
                self.seen = SimpleNamespace(
                    begin_delivery=lambda scope, eid: True,
                    finish_delivery=lambda scope, eid, state: None,
                )

            def accepts(self, m):
                return True

            def record_context_delivery(self, principal, conv, reply):
                recorded.append((principal, conv.peer, reply))

        gw = object.__new__(PlatformGateway)

        async def fake_change(runtime, m, r, add):
            return "已将该群加入白名单。"

        gw._change_admission = fake_change
        ev = FakeEvent()
        ok = asyncio.run(gw._group_whitelist_command(FakeRuntime(), msg, ev))
        self.assertTrue(ok)
        self.assertEqual(sent_plain, [])
        self.assertEqual(len(sent_fenced), 1)
        self.assertIn("已将该群加入白名单", sent_fenced[0])
        self.assertEqual(recorded, [("owner-1", "138250629201253710", "已将该群加入白名单。")])

    def test_shared_action_no_duplicate_resolve_or_tokenless_read(self):
        from unittest.mock import patch
        from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
        from fat_fish.core.identity import Role
        from fat_fish.gateway.xhs_commands import XhsRuntime

        addr = ProviderId("xhs", "xhs")
        msg = MessageEvent(
            conversation=Conversation(addr, self.bot, ChatKind.PRIVATE, self.peer, "dm"),
            sender=Account(addr, self.peer),
            message_id="sh-1",
            timestamp=100.0,
            text="分享卡片",
        )
        nid = "d" * 24
        resolve_calls = []
        comment_calls = []
        read_calls = []

        class FakeReader:
            def __init__(self, browser, authorize, root, expected, *, targets=None, authors=None):
                self._targets = targets or {}
                self.account = expected
                self.root = root

            async def resolve_missing_token(self, note_id, title):
                resolve_calls.append((note_id, title))
                return None

            async def comments(self, source, *, public_evidence=False):
                comment_calls.append(source)
                raise AssertionError("comments should not be called on tokenless share after failed resolve")

        class FakeEvent:
            def get_extra(self, k, default=None):
                return "让本科生慢科研？何不食肉糜？" if k == "_ffa_xhs_card_title" else default

        class FakeSession:
            def __init__(self, root):
                self.expected = self.expected_uid

        FakeSession.expected_uid = self.bot
        cmds = object.__new__(XhsRuntime)
        cmds.gateway = SimpleNamespace(
            memory_bridge=SimpleNamespace(),
            identities=SimpleNamespace(),
            permissions=SimpleNamespace(authorize=lambda *a, **k: True),
        )
        cmds.browser = object()
        cmds.root = Path(self.tmp.name)
        cmds._targets = {}
        cmds._authors = {}
        cmds.enabled = lambda: True

        async def fake_handle_read(*args, **kwargs):
            read_calls.append(args)
            return "fallback"

        fake_runtime = SimpleNamespace(
            authorize=lambda m: SimpleNamespace(role=Role.OWNER, principal_id="owner-1"),
        )
        admission = SimpleNamespace(role=Role.OWNER, principal_id="owner-1")
        share_url = f"https://www.xiaohongshu.com/explore/{nid}"

        with patch("fat_fish.gateway.xhs_commands.Session", FakeSession), \
                patch("fat_fish.gateway.xhs_commands.BrowserReader", FakeReader), \
                patch("fat_fish.gateway.xhs_read.handle_read", side_effect=fake_handle_read):
            result = asyncio.run(cmds.dispatch(
                fake_runtime, msg, admission, ["/xhs", "shared", share_url], FakeEvent(),
            ))

        self.assertEqual(len(resolve_calls), 1)
        self.assertEqual(comment_calls, [])
        self.assertEqual(read_calls, [])
        self.assertIn("暂无法直接读取公开正文", result)

    def test_single_multiline_plain_stays_one_bubble_preserving_newlines(self):
        import sys
        import types
        from unittest.mock import patch
        from fat_fish.adapters.xhs_astrbot_native import create_chat_event
        from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId

        class FakeAstrMessageEvent:
            def __init__(self, text, payload, meta, session_id):
                self._extras = {}
            def set_extra(self, k, v):
                self._extras[k] = v
            def get_extra(self, k, default=None):
                return self._extras.get(k, default)

        class FakeMeta:
            def __init__(self, name, description, id, **kwargs):
                self.name = name
                self.id = id

        fake_modules = {
            "astrbot": types.ModuleType("astrbot"),
            "astrbot.api": types.ModuleType("astrbot.api"),
            "astrbot.api.message_components": types.SimpleNamespace(
                At=lambda qq: ("at", qq),
                Plain=lambda t: ("plain", t),
                Image=types.SimpleNamespace(fromURL=lambda u: ("image", u)),
                Record=types.SimpleNamespace(fromURL=lambda u: ("record", u)),
                Reply=lambda id, chain=None, sender_id=None, message_str="": ("reply", id),
            ),
            "astrbot.core": types.ModuleType("astrbot.core"),
            "astrbot.core.platform": types.ModuleType("astrbot.core.platform"),
            "astrbot.core.platform.astr_message_event": types.SimpleNamespace(AstrMessageEvent=FakeAstrMessageEvent),
            "astrbot.core.platform.astrbot_message": types.SimpleNamespace(
                AstrBotMessage=lambda: SimpleNamespace(),
                MessageMember=lambda uid: SimpleNamespace(user_id=uid),
            ),
            "astrbot.core.platform.message_type": types.SimpleNamespace(
                MessageType=SimpleNamespace(FRIEND_MESSAGE="friend", GROUP_MESSAGE="group"),
            ),
            "astrbot.core.platform.platform_metadata": types.SimpleNamespace(PlatformMetadata=FakeMeta),
        }

        sent = []
        class FakeProvider:
            async def send_text(self, conv_id, text, *, kind="private"):
                sent.append((conv_id, text, kind))
                return {"conv_id": conv_id, "store_id": 101, "cleared": True, "verified": True}

        addr = ProviderId("xhs", "xhs")
        msg = MessageEvent(
            conversation=Conversation(addr, self.bot, ChatKind.PRIVATE, self.peer, "dm"),
            sender=Account(addr, self.peer),
            message_id="help-1",
            timestamp=100.0,
            text="/help",
        )
        with patch.dict(sys.modules, fake_modules):
            event = create_chat_event(msg, FakeProvider(), SimpleNamespace())

        class Plain:
            def __init__(self, text):
                self.text = text

        help_text = "【系统】帮助菜单\n/help 查看帮助\n/groupmode 切换群聊模式\n/whitelist 管理白名单"
        async def allow(preflight=False):
            return True
        receipt = asyncio.run(event.fenced_send(SimpleNamespace(chain=[Plain(help_text)]), allow))
        self.assertTrue(receipt.verified)
        self.assertEqual(sent, [(self.peer, help_text, "private")])
