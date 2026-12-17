import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fat_fish.adapters.astrbot_communication import convert
from fat_fish.communication.model import Account, ProviderId
from fat_fish.external_platform.image_publication import image_description
from fat_fish.external_platform.publication import PublicationStore
from fat_fish.gateway.platform_gateway import PlatformGateway
from test_bili_image_publication import PNG
from test_communication import NativeEvent, Reply, VerifiedProvider


def intent(action, *, images="current", source="none"):
    return SimpleNamespace(completion_text=json.dumps({"action": action, "images": images, "source": source}))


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
        self.assertEqual(pending[1], "bili-dynamic", event.sent)
        return pending

    async def create_delete_preview(self):
        from test_bili_dynamic_revision import detail

        tool = self.gateway.path.parent / "bili.mjs"
        tool.touch()
        reader = SimpleNamespace(read_text_detail=AsyncMock(return_value=detail("原动态的正文")),
                                 read_image=AsyncMock())
        with patch.dict("os.environ", {"FFA_BILI_WHALE_CLI": str(tool), "FFA_BILI_BOT_UID": "42",
                                       "FFA_BILI_ENABLE_DYNAMIC_DELETE": "1"}), patch(
            "fat_fish.external_platform.bili_dynamic_detail.WhalePublicDynamicReader", return_value=reader,
        ):
            event, downstream = await self.run_message("/bili revise delete https://www.bilibili.com/opus/55")
        downstream.assert_not_awaited()
        self.assertTrue(event.stopped)
        self.assertIn("明确同意删除", self.gateway._deliver_publication_preview.await_args.args[4])
        pending = self.gateway.pending.peek(self.actor, self.room.storage_key)
        self.assertEqual(pending[1], "bili-dynamic-revision")
        return pending

    async def test_natural_confirmation_applies_only_to_current_deletion_after_admin_receipt(self):
        from fat_fish.core.identity import Role

        target = Account(self.provider_id, "67")
        role_before = self.runtime.identities.resolve_principal(target)[1]
        self.gateway.pending.issue(self.actor, self.room.storage_key, "global-admin", (target, Role.ADMIN))
        self.gateway.context.conversation_manager = SimpleNamespace(
            get_curr_conversation_id=AsyncMock(return_value="conversation"),
            get_conversation=AsyncMock(return_value=SimpleNamespace(
                user_id="office:FriendMessage:32", history=json.dumps([
                    {"role": "assistant", "content": "此前已授予某账号全局管理员权限。"},
                ], ensure_ascii=False),
            )),
        )
        current = await self.create_delete_preview()
        ledger = PublicationStore(self.gateway.path.with_name("ffa-external-operations.db"))
        self.model.return_value = intent("confirm")

        async def submit(runtime, message, admission, args, event, *, confirmed):
            operation, version, digest = current[2][:3]
            self.assertTrue(confirmed)
            self.assertEqual(args, ("send", operation, str(version), digest))
            self.assertEqual(ledger.operation_state(self.actor[0], operation, version, digest), "approved")
            claim = ledger.claim(self.actor[0], operation, version, digest, authorize=lambda: True)
            self.assertEqual(claim["kind"], "bilibili_dynamic_delete")
            self.assertEqual(claim["target"], "55")
            return "B 站已接受删除请求，公开状态仍待核验。"

        with patch.object(self.gateway, "_bili_dynamic_revision_command", side_effect=submit) as dispatch:
            event, downstream = await self.run_message("确认")
            downstream.assert_not_awaited()
            self.assertEqual(len(event.sent), 1)
            self.assertIn("请指定待确认操作", event.sent[0])
            dispatch.assert_not_awaited()
            choices = self.gateway.pending.choices(self.actor, self.room.storage_key)
            delete_id = next(key for key, kind in choices.items() if kind == "bili-dynamic-revision")
            event, downstream = await self.run_message("/confirm " + delete_id)
            self.assertIn("B 站已接受删除请求", event.sent[0])
            await self.run_message("/confirm")
            dispatch.assert_awaited_once()
        self.model.assert_awaited_once()
        self.assertIsNone(self.model.await_args.kwargs["func_tool"])
        inputs = json.loads(self.model.await_args.kwargs["prompt"])
        self.assertIn("全局管理员", inputs["同一私聊近期消息"][0]["文字"])
        self.assertEqual(inputs["最新预览"], {"操作": "删除", "目标链接": "https://www.bilibili.com/opus/55",
                                            "送达形式": "会话消息", "素材类型": "纯文字，未附图",
                                            "正文节选": "原动态的正文", "附图数量": 0})
        self.assertEqual(self.runtime.identities.resolve_principal(target)[1], role_before)
        self.assertEqual(self.gateway.pending.peek(self.actor, self.room.storage_key)[1], "global-admin")
        admin_id = next(key for key, kind in choices.items() if kind == "global-admin")
        await self.run_message("/cancel " + admin_id)
        self.assertIsNone(self.gateway.pending.peek(self.actor, self.room.storage_key))

    async def test_natural_deletion_ambiguity_and_cancellation_do_not_dispatch(self):
        current = await self.create_delete_preview()
        self.model.side_effect = [
            intent("edit"),
            intent("cancel"),
        ]
        with patch.object(self.gateway, "_bili_dynamic_revision_command") as dispatch:
            event, downstream = await self.run_message("现在删了会有什么影响？")
            downstream.assert_not_awaited()
            self.assertIn("你是要删除刚才预览中的动态吗", event.sent[0])
            self.assertEqual(current, self.gateway.pending.peek(self.actor, self.room.storage_key))
            event, downstream = await self.run_message("还是保留这条吧")
            downstream.assert_not_awaited()
            self.assertEqual(event.sent, ["【系统】已取消待确认操作。"])
            dispatch.assert_not_called()
        self.assertIsNone(self.gateway.pending.peek(self.actor, self.room.storage_key))

    async def test_natural_deletion_replacement_or_expiry_during_classification_never_dispatches(self):
        from fat_fish.core.identity import Role

        room = self.room.storage_key
        target = Account(self.provider_id, "67")
        for mode in ("new admin action", "expired"):
            with self.subTest(mode=mode):
                current = await self.create_delete_preview()

                async def classify(**_):
                    if mode == "new admin action":
                        self.gateway.pending.issue(self.actor, room, "global-admin", (target, Role.ADMIN))
                    else:
                        self.time = current[3]
                    return intent("confirm")

                self.model.side_effect = classify
                with patch.object(self.gateway, "_bili_dynamic_revision_command") as dispatch:
                    event, downstream = await self.run_message("确定")
                    downstream.assert_not_awaited()
                    self.assertIn("变化或过期", event.sent[0])
                    dispatch.assert_not_called()
                remaining = self.gateway.pending.peek(self.actor, room)
                if mode == "new admin action":
                    self.assertEqual(remaining[1], "global-admin")
                else:
                    self.assertIsNone(remaining)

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
            intent("edit"), SimpleNamespace(completion_text="这回就轻松聊聊。"),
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

    async def test_qq_image_revision_keeps_concrete_correction_in_preview_flow(self):
        address = ProviderId("qq", "preview-qq")
        self.runtime.register(VerifiedProvider(address))
        await self.runtime.enable(address)
        qq_owner = Account(address, "32")
        identities = self.runtime.identities
        invite = identities.invite(self.owner, self.owner, qq_owner)
        identities.confirm_platform_link(qq_owner, invite)
        event = NativeEvent("aiocqhttp", address.instance, ident="3002",
                            text="内容不对，应该是针对那张哆啦A梦漫画的笑点解析")
        source = convert(event)
        actor = (identities.principal_id(qq_owner), qq_owner.storage_key)
        scope = source.conversation.storage_key
        store = PublicationStore(self.gateway.path.with_name("ffa-external-operations.db"))
        operation = "image-preview"
        body = "这是一段泛泛的晚安感想。"
        version, digest = store.save(actor[0], operation, {
            "body": body, "audience": "public", "kind": "bilibili_dynamic_image",
            "account": "42", "media": [image_description(PNG)],
        }, previous_version=0, image=PNG)
        self.assertTrue(store.previewed(actor[0], operation, version, digest, artifact=("text", "a" * 64)))
        self.gateway.pending.issue(actor, scope, "bili-dynamic", (operation, version, digest, None))
        original = self.gateway.pending.peek(actor, scope)
        self.time += 58
        self.model.return_value = intent("edit")
        downstream = AsyncMock()

        async def generate(runtime, message, admission, native_event, request, allowed, *, expected_pending, image_source, content_source):
            self.assertEqual(request, ("edit", event.message_str))
            self.assertEqual(image_source, "current")
            self.assertEqual(content_source, "none")
            self.assertEqual(expected_pending, original)
            self.assertTrue(allowed())
            return await self.gateway._bili_publication_command(
                runtime, message, admission, ("edit", operation, str(version)), native_event,
                generated="新草稿聚焦漫画中的笑点。",
            )

        with patch.dict("os.environ", {"FFA_BILI_BOT_UID": "42"}), patch.object(
            self.gateway, "_natural_bili_publication", side_effect=generate,
        ) as generate_preview:
            await self.gateway.run(event, downstream)

        downstream.assert_not_awaited()
        generate_preview.assert_awaited_once()
        self.assertTrue(event.stopped)
        inputs = json.loads(self.model.await_args.kwargs["prompt"])
        self.assertEqual(inputs["最新预览"]["正文节选"], body)
        self.assertEqual(inputs["最新预览"]["素材类型"], "图文")
        self.assertEqual(inputs["最新预览"]["附图数量"], 1)
        current = self.gateway.pending.peek(actor, scope)
        self.assertEqual(current[2][:2], (operation, version + 1))
        self.assertEqual(current[3], self.time + 90)
        draft = store.draft(actor[0], operation)
        self.assertEqual(draft["payload"]["media"], [image_description(PNG)])
        self.assertIn("笑点", draft["payload"]["body"])

    async def test_natural_confirmation_dispatches_exact_preview_once(self):
        original = await self.create_draft()
        store = PublicationStore(self.gateway.path.with_name("ffa-external-operations.db"))
        self.model.return_value = intent("confirm")

        async def claim(owner, operation, version, digest, **options):
            self.assertEqual((owner, operation, version, digest), (self.actor[0], *original[2][:3]))
            self.assertEqual(store.operation_state(owner, operation, version, digest), "approved")
            self.assertIsNotNone(store.claim(owner, operation, version, digest, **options))
            return "unknown"

        dispatch = AsyncMock(side_effect=claim)
        with patch.object(self.gateway, "_bili_text_publication", return_value=SimpleNamespace(dispatch_manual=dispatch)):
            event, downstream = await self.run_message("可以发了")
            downstream.assert_not_awaited()
            self.assertTrue(event.stopped)
            self.assertEqual(len(event.sent), 1)
            self.assertIn("结果待核对", event.sent[0])
            await self.run_message("/confirm")
        dispatch.assert_awaited_once()
        self.model.assert_awaited_once()
        classifier = json.loads(self.model.await_args.kwargs["prompt"])
        self.assertEqual(classifier["当前主人消息"], "可以发了")
        self.assertEqual(classifier["最新预览"]["正文节选"], "初稿，写得正式。")
        self.assertIsNone(self.gateway.pending.peek(self.actor, self.room.storage_key))

    async def test_natural_cancel_sends_once(self):
        await self.create_draft()
        self.model.return_value = intent("cancel")
        event, downstream = await self.run_message("取消。")
        downstream.assert_not_awaited()
        self.model.assert_awaited_once()
        self.assertTrue(event.stopped)
        self.assertEqual(event.sent, ["【系统】已取消待确认操作。"])
        self.assertIsNone(self.gateway.pending.peek(self.actor, self.room.storage_key))

    async def test_hard_phrasings_do_not_override_model_and_slash_still_cancels(self):
        original = await self.create_draft()
        self.model.side_effect = [intent("chat"), intent("chat")]
        generate = AsyncMock()
        with patch.object(self.gateway, "_natural_bili_publication", generate), patch.object(
            self.gateway, "_bind_management", wraps=self.gateway._bind_management,
        ) as management:
            for wording in ("内容不对，应该讲刚才那张图", "取消"):
                event, downstream = await self.run_message(wording)
                downstream.assert_awaited_once()
                self.assertFalse(event.stopped)
                self.assertIsNone(management.call_args.args[-1])
                self.assertEqual(self.gateway.pending.peek(self.actor, self.room.storage_key), original)
            event, downstream = await self.run_message("/cancel")
        generate.assert_not_awaited()
        self.assertEqual(self.model.await_count, 2)
        downstream.assert_not_awaited()
        self.assertIn("已取消", event.sent[0])

    async def test_fresh_natural_publication_uses_verified_context_and_classifier_selected_image_scope(self):
        self.gateway.context.conversation_manager = SimpleNamespace(
            get_curr_conversation_id=AsyncMock(return_value="conversation"),
            get_conversation=AsyncMock(return_value=SimpleNamespace(
                user_id="office:FriendMessage:32", history=json.dumps([
                    {"role": "user", "content": "聊的那两张漫画我想发 B 站"},
                    {"role": "assistant", "content": "可以先写一条动态草稿"},
                ], ensure_ascii=False),
            )),
        )
        self.gateway._record_command((self.actor[0], self.room.storage_key), ("/bili", "publish"), "刚才已送达预览。")
        self.model.side_effect = [
            intent("chat"), intent("clarify"),
            intent("draft", images="recent"),
        ]
        with patch.object(self.gateway, "_natural_bili_publication", AsyncMock(return_value="此处仅模拟生成草稿。")) as draft:
            _, downstream = await self.run_message("发一条 B 站动态只是个例子，不用真的起草。")
            downstream.assert_awaited_once()
            draft.assert_not_awaited()
            event, downstream = await self.run_message("发一条怎么样？")
            downstream.assert_not_awaited()
            self.assertIn("你是想起草", event.sent[0])
            draft.assert_not_awaited()
            _, downstream = await self.run_message("拿刚讨论的两张漫画发一条吧")
            downstream.assert_not_awaited()
            draft.assert_awaited_once()
            self.assertEqual(draft.await_args.args[4], ("draft_platform_context", "拿刚讨论的两张漫画发一条吧"))
            self.assertEqual(draft.await_args.kwargs["image_source"], "recent")
            self.assertEqual(draft.await_args.kwargs["content_source"], "none")
        self.assertIsNone(self.gateway.pending.peek(self.actor, self.room.storage_key))
        evidence = json.loads(self.model.await_args.kwargs["prompt"])
        self.assertIn("发 B 站", evidence["同一私聊近期消息"][0]["文字"])
        self.assertIn("送达预览", evidence["同一私聊近期系统回执"][0])
        self.assertIsNone(self.model.await_args.kwargs["func_tool"])

    async def test_unrelated_chat_and_ambiguous_followup_do_not_mutate_preview(self):
        original = await self.create_draft()
        self.model.side_effect = [
            intent("chat"), SimpleNamespace(completion_text="anything else"),
        ]
        event, downstream = await self.run_message("把预览按钮挪到左边应该好看些，你觉得呢？")
        downstream.assert_awaited_once()
        self.assertFalse(event.stopped)
        self.assertEqual(original, self.gateway.pending.peek(self.actor, self.room.storage_key))

        event, downstream = await self.run_message("啊，那个……")
        downstream.assert_not_awaited()
        self.assertTrue(event.stopped)
        self.assertEqual(len(event.sent), 1)
        self.assertIn("直接发布刚才这版，还是要改稿", event.sent[0])
        self.assertEqual(original, self.gateway.pending.peek(self.actor, self.room.storage_key))

    async def test_natural_confirmation_after_preview_expiry_stays_in_chat(self):
        original = await self.create_draft()
        self.time = original[3]
        event, downstream = await self.run_message("可以发了")
        downstream.assert_awaited_once()
        self.model.assert_not_awaited()
        self.assertEqual(event.sent, [])
        self.assertIsNone(self.gateway.pending.peek(self.actor, self.room.storage_key))

    async def test_preview_replacement_during_classification_prevents_confirmation(self):
        original = await self.create_draft()
        replacement = ("other-operation", 2, "b" * 64, None)

        async def replace_preview(**_):
            self.gateway.pending.issue(self.actor, self.room.storage_key, original[1], replacement)
            return intent("confirm")

        self.model.side_effect = replace_preview
        with patch.object(self.gateway, "_bili_text_publication") as publication:
            event, downstream = await self.run_message("确认")
        publication.assert_not_called()
        self.model.assert_awaited_once()
        downstream.assert_not_awaited()
        self.assertIn("变化或过期", event.sent[0])
        self.assertEqual(self.gateway.pending.peek(self.actor, self.room.storage_key)[2], replacement)

    async def test_expiry_during_classification_prevents_revision(self):
        original = await self.create_draft()

        async def expire(**_):
            self.time = original[3]
            return intent("edit")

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
        captured = self.gateway._bili_draft_quotes[(self.actor, self.room.storage_key)]
        digest = captured.text_digests[0]
        self.assertEqual(captured.pending, original)
        self.assertEqual(captured.native_id, "42")
        self.provider.verify_private_bot_quote = AsyncMock(return_value=("41", digest))
        self.model.return_value = intent("cancel")
        event, downstream = await self.run_message("取消", parts=(Reply("41", "900"),))
        downstream.assert_not_awaited()
        self.assertIn("无法核对为当前预览", event.sent[0])
        self.assertEqual(original, self.gateway.pending.peek(self.actor, self.room.storage_key))

        self.provider.verify_private_bot_quote.return_value = ("42", digest)
        event, downstream = await self.run_message("取消", parts=(Reply("42", "900"),))
        downstream.assert_not_awaited()
        self.assertEqual(event.sent, ["【系统】已取消待确认操作。"])
        self.assertIsNone(self.gateway.pending.peek(self.actor, self.room.storage_key))

    async def test_pdf_acknowledgement_drives_current_text_only_revision_and_cancel(self):
        from contextlib import closing
        import sqlite3
        from fat_fish.communication.model import Capability, NativeReplyReceipt

        del self.gateway._deliver_publication_preview
        self.provider.capabilities |= {Capability.FILE, Capability.MEDIA}
        native_ids = iter(("om_initial_pdf", "om_revised_pdf"))

        async def send(target, message, allowed):
            self.assertTrue(allowed())
            self.assertEqual(target, self.room)
            self.assertEqual(message.media[0].kind, "file")
            return NativeReplyReceipt(next(native_ids), True)

        self.provider.send_checked = AsyncMock(side_effect=send)
        self.provider.verify_private_file_quote = AsyncMock(return_value=True)
        self.model.side_effect = [intent("edit"), intent("cancel"), intent("cancel")]

        def preview_file(folder, *_args, **_kwargs):
            path = Path(folder) / "bili.pdf"
            path.write_bytes(b"fixture")
            return path

        with patch("fat_fish.external_platform.publication_preview.render_publication_preview", side_effect=preview_file), patch(
            "fat_fish.gateway.bili_publication.generate_publication", new=AsyncMock(return_value="新版正文。"),
        ):
            original = await self.create_draft()
            self.assertEqual(self.gateway._bili_draft_quotes[(self.actor, self.room.storage_key)].native_id, "om_initial_pdf")
            _, downstream = await self.run_message("太正式了，俏皮一些，写清学到了什么", parts=(Reply("om_initial_pdf", "900"),))
            downstream.assert_not_awaited()
            projected = json.loads(self.model.await_args.kwargs["prompt"])
            self.assertTrue(projected["引用已核验为当前预览"])
            self.assertEqual(projected["最新预览"]["送达形式"], "PDF 附件")
            self.assertEqual(projected["最新预览"]["素材类型"], "纯文字，未附图")
            revised = self.gateway.pending.peek(self.actor, self.room.storage_key)
            self.assertEqual(revised[2][:2], (original[2][0], 2))
            event, _ = await self.run_message("不发了", parts=(Reply("om_initial_pdf", "900"),))
            self.assertIn("无法核对为当前预览", event.sent[0])
            self.assertEqual(self.gateway.pending.peek(self.actor, self.room.storage_key), revised)

            event, downstream = await self.run_message("不发了", parts=(Reply("om_revised_pdf", "900"),))
            downstream.assert_not_awaited()
            self.assertEqual(event.sent, ["【系统】已取消待确认操作。"])
            self.assertIsNone(self.gateway.pending.peek(self.actor, self.room.storage_key))
        self.assertEqual(self.provider.send_checked.await_count, 2)
        with closing(sqlite3.connect(self.runtime.seen.path)) as db:
            native_receipts = {row[0] for row in db.execute("SELECT message_id FROM delivery_receipt")}
        self.assertEqual(native_receipts, {"om_initial_pdf", "om_revised_pdf"})

    async def test_reference_to_expired_delivered_pdf_is_not_treated_as_new_draft(self):
        self.gateway._deliver_publication_preview.return_value = ("pdf", "a" * 64)

        async def delivered(_runtime, _message, event, *_args, **_kwargs):
            event.set_extra("_ffa_bili_preview_native_id", "om_expired")
            return "pdf", "a" * 64

        self.gateway._deliver_publication_preview.side_effect = delivered
        pending = await self.create_draft()
        self.time = pending[3]
        event, downstream = await self.run_message("帮我改一改这份动态草稿", parts=(Reply("om_expired", "900"),))
        downstream.assert_not_awaited()
        self.model.assert_not_awaited()
        self.assertIn("变化或过期", event.sent[0])
