"""Bilibili publication coordination, previews and receipt recovery."""
import asyncio
from dataclasses import dataclass
from hashlib import sha256
import json
import logging
import os
import re
import sqlite3
from pathlib import Path
import time

from fat_fish.external_platform.authorization_expiry import format_expiry, parse_expiry
from fat_fish.communication.model import Capability, ChatKind, key
from fat_fish.core.identity import Role
from fat_fish.external_platform.bili_plain_text import bili_plain_text
from fat_fish.memory.experience import sensitive_information
from fat_fish.persona.chat_settings import feature_enabled
from fat_fish.commands.bili_help import bili_help
from fat_fish.commands.bili_schedule import expand_schedule
from fat_fish.gateway.management_event import settings_reply
from fat_fish.gateway.publication_request import (
    generate_publication, publication_context,
)


logger = logging.getLogger(__name__)





@dataclass(frozen=True)
class _BiliPreviewContext:
    pending: tuple
    format: str
    native_id: str | None
    text_digests: tuple[str, ...]


def remember_bili_preview_quote(self, actor, room, event, artifact, receipt):
    native_id = getattr(event, "get_extra", lambda _: None)("_ffa_bili_preview_native_id")
    from fat_fish.gateway.quote_context import quote_text_digest

    scope = (actor, room)
    self._bili_draft_quotes[scope] = _BiliPreviewContext(
        self.pending.peek(actor, room), artifact[0], native_id,
        (quote_text_digest(receipt), quote_text_digest("【系统】" + receipt)) if artifact[0] == "text" else (),
    )
    self._bili_draft_quotes.move_to_end(scope)
    if len(self._bili_draft_quotes) > 128:
        self._bili_draft_quotes.popitem(last=False)


async def publication_intent_context(self, slot, message, event, actor):
    from fat_fish.gateway.quote_context import PublicationQuote

    native_filter = getattr(slot.provider, "filter_recalled_history", None)
    filter_recalled = (lambda rows: native_filter(message.conversation, (), rows)) if native_filter else None
    chat, _, _ = await publication_context(
        self.context, event.unified_msg_origin, filter_recalled=filter_recalled,
    )
    receipts = self._recent_commands((actor[0], message.conversation.storage_key))
    quote = event.get_extra("_ffa_publication_quote")
    verified = None
    if isinstance(quote, PublicationQuote) and quote.message_id == message.reply_to and await asyncio.to_thread(quote.allowed):
        verified = {"文字": quote.text[:300] if not sensitive_information(quote.text) else "",
                    "原图数": len(quote.images)}
    return chat, receipts, verified


async def publication_followup(self, slot, message, event, actor, pending, allowed):
    from fat_fish.gateway.pending_publication_intent import PENDING_PUBLICATION_ACTIONS, pending_publication_followup

    text = message.text.strip()
    if not text or text.startswith("/") or event.get_extra("_ffa_material"):
        return None
    room = message.conversation.storage_key
    delivery = self._bili_draft_quotes.get((actor, room))
    quoted_preview = bool(delivery and delivery.native_id and delivery.native_id == message.reply_to)
    if not pending or pending[1] not in PENDING_PUBLICATION_ACTIONS:
        return "changed" if quoted_preview else None
    if self.pending.peek(actor, room) != pending:
        return "changed"
    deleting = pending[1] == "bili-dynamic-revision"
    preparing = pending[1] == "bili-dynamic-preparing"
    verified_quote = False
    if quoted_preview and delivery.pending == pending:
        try:
            if delivery.format == "text":
                verify = getattr(slot.provider, "verify_private_bot_quote", None)
                proof = await verify(event, message) if verify else None
                verified_quote = bool(proof and proof[0] == message.reply_to and proof[1] in delivery.text_digests)
            else:
                verify = getattr(slot.provider, "verify_private_file_quote", None)
                verified_quote = bool(verify and await verify(event, message))
        except (OSError, PermissionError, TypeError, ValueError):
            verified_quote = False
        if not verified_quote:
            return "unverified_quote"

    preview = None
    if not preparing:
        from fat_fish.external_platform.publication import PublicationStore

        operation, version, digest, _ = pending[2]

        def preview_context():
            ledger = PublicationStore(self.path.with_name("ffa-external-operations.db"))
            draft = ledger.draft(actor[0], operation)
            if (not draft or draft["version"] != version or draft["digest"] != digest
                    or ledger.operation_state(actor[0], operation, version, digest) != "previewed"):
                return None
            document = draft["payload"]
            format = delivery.format if delivery and delivery.pending == pending else None
            if deleting:
                from fat_fish.external_platform.dynamic_revision import revision_images

                if document.get("kind") != "bilibili_dynamic_delete":
                    return False
                target = document.get("target")
                if not isinstance(target, str) or not re.fullmatch(r"[1-9][0-9]{0,23}", target):
                    return None
                body = document.get("previous_body")
                media = revision_images(document)
                scope = {"操作": "删除", "目标链接": f"https://www.bilibili.com/opus/{target}"}
            else:
                body, media = document.get("body"), document.get("media")
                scope = {"操作": "发布 B 站动态", "受众": "公开"}
            count = len(media) if isinstance(media, (list, tuple)) else 0
            return {
                **scope,
                "送达形式": {"pdf": "PDF 附件", "word": "Word 附件", "text": "会话消息"}.get(format, "当前会话"),
                "素材类型": "图文" if count else "纯文字，未附图",
                "正文节选": body[:300] if isinstance(body, str) and not sensitive_information(body) else "",
                "附图数量": count,
            }

        try:
            preview = await asyncio.to_thread(preview_context)
        except (OSError, sqlite3.Error, ValueError):
            return "changed"
        if preview is None:
            return "changed"
        if preview is False:
            return None
    chat, receipts, quote_material = await self._publication_intent_context(slot, message, event, actor)
    if not await asyncio.to_thread(allowed) or self.pending.peek(actor, room) != pending:
        return "changed"
    decision = await pending_publication_followup(
        self.context, event.unified_msg_origin, text, preview=preview, chat=chat, receipts=receipts,
        quote=quote_material, quoted=verified_quote, images=len(message.media), deleting=deleting, preparing=preparing,
        recent_images=await asyncio.to_thread(self._recent_publication_images.count, (actor, room)),
    )
    action = decision.action
    logger.info("FFA Bilibili publication follow-up classified as %s", action)
    if action == "chat":
        return decision
    if self.pending.peek(actor, room) != pending:
        return "changed"
    if message.media and action in {"confirm", "cancel"}:
        return "clarify"
    if quoted_preview and action == "draft" and not verified_quote:
        return "unverified_quote"
    if (message.reply_to and not verified_quote and action != "draft"
            and not (action == "edit" and decision.images == "quote" and quote_material and quote_material["原图数"])):
        return "unverified_quote"
    return decision


async def natural_bili_publication(self, runtime, message, admission, event, request, allowed, *,
                                    expected_pending=None, image_source="current", content_source="none"):
    from fat_fish.external_platform.image_publication import MAX_PUBLICATION_IMAGES
    from fat_fish.external_platform.publication import PublicationStore
    from fat_fish.gateway.publication_image import (
        native_publication_images, observe_publication_images, publication_images, publication_vision_provider,
    )
    from fat_fish.gateway.publication_request import (
        bili_publication_context, needs_image_observation, publication_image_reference, referenced_publication_prose,
    )
    from fat_fish.gateway.quote_context import PublicationQuote
    from fat_fish.integrations.bilibili_read import claims, read_target, resolve
    from fat_fish.integrations.web_search import URL

    action, instruction = request
    principal = admission.principal_id
    room = message.conversation.storage_key
    actor = (principal, message.sender.storage_key)
    photo_scope = (actor, room)
    if (message.conversation.kind is not ChatKind.PRIVATE or admission.role != Role.OWNER
            or event.get_extra("_ffa_material") or not await asyncio.to_thread(allowed)):
        return "请由主人在已认证的私聊中发送发布要求。"
    if len(message.media) > MAX_PUBLICATION_IMAGES or any(media.kind != "image" for media in message.media):
        return f"图文草稿最多可附 {MAX_PUBLICATION_IMAGES} 张图片。"
    quote = event.get_extra("_ffa_publication_quote")
    if not isinstance(quote, PublicationQuote) or quote.message_id != getattr(message, "reply_to", None):
        quote = None
    elif not await asyncio.to_thread(quote.allowed):
        return "引用的原消息已不可用，请重新发送这次要使用的文案或图片。"
    contextual_platform = action == "draft_platform_context"
    if contextual_platform:
        action = "draft"
    recent = ()
    _, count = publication_image_reference(instruction)
    if image_source in {"quote", "recent"}:
        if message.media:
            return "你同时发了新图，又提到了以前的图片。请说明这条动态要使用哪组图。"
        if count is not None and not 1 <= count <= MAX_PUBLICATION_IMAGES:
            return f"一次图文草稿最多可附 {MAX_PUBLICATION_IMAGES} 张图片。"
        if image_source == "quote":
            if quote is None or not quote.images:
                return "未能核实引用消息里的图片，请重新发送要使用的图片。"
            if len(quote.images) > MAX_PUBLICATION_IMAGES or count is not None and len(quote.images) != count:
                return "引用的原消息所含图片数量与本次要求不符，请重新发送要使用的图片。"
            recent = quote.images
        else:
            recent = await asyncio.to_thread(self._recent_publication_images.resolve, photo_scope, count)
        if not recent:
            return "当前私聊里没有足够的近期图片，请重新发送要附的图。"
    prior = self.pending.peek(actor, room)
    evidence = None
    previous = None
    args = ("draft",)
    if action == "edit":
        if expected_pending is not None and prior != expected_pending:
            return "预览已变化或过期，请重新提出发布要求。"
        if not prior or prior[1] != "bili-dynamic":
            return "当前没有可修改的动态预览。请重新提出发布要求。"
        operation, version, _, evidence = prior[2]
        ledger = await asyncio.to_thread(PublicationStore, self.path.with_name("ffa-external-operations.db"))
        previous = await asyncio.to_thread(ledger.draft, principal, operation)
        if not previous or previous["version"] != version or self.pending.peek(actor, room) != prior:
            return "预览已变化或过期，请重新提出发布要求。"
        args = ("edit", operation, str(version))
    if not instruction:
        return "请告诉我想发布什么，或希望怎样修改草稿。"
    if message.media and callable(getattr(event, "get_messages", None)):
        refs = event.get_extra("_ffa_publication_current_images")
        if refs is None:
            refs = native_publication_images(event)
        if len(refs) != len(message.media):
            return "未能核实这条消息附带的图片，请重新发送要使用的图片。"
    else:
        refs = tuple(part.reference for part in message.media) or recent
    attachments = len(refs)
    if previous and not refs:
        refs = self._recent_publication_images.draft_references(photo_scope, prior[2][:3])
        attachments = len(previous["payload"].get("media") or ())
    observation = self._recent_publication_images.observation(photo_scope, refs) if refs else None
    photo_inputs = self._recent_publication_images.source_inputs(photo_scope, refs)
    photo_guards = self._recent_publication_images.source_guards(photo_scope, recent)
    if observation is not None:
        photo_inputs += observation.inputs
    slot = getattr(runtime, "connections", {}).get(message.conversation.provider)
    native = getattr(slot, "provider", None)
    is_recalled = getattr(native, "is_recalled", None)
    native_filter = getattr(native, "filter_recalled_history", None)
    filter_recalled = (lambda rows: native_filter(message.conversation, (), rows)) if native_filter else None
    before = self.pending.peek(actor, room)
    if action == "edit" and before != prior:
        return "预览已变化或过期，请重新提出发布要求。"
    chat, recent_history_source, persona_id = await publication_context(
        self.context, event.unified_msg_origin, filter_recalled=filter_recalled)
    nearby = ()
    if contextual_platform and quote:
        nearby = tuple([(text, verify) for text, verify in quote.nearby
                        if bili_publication_context(text) and await asyncio.to_thread(verify)])
    if contextual_platform and not (before and before[1] == "bili-dynamic"
            or quote and bili_publication_context(quote.text)
            or nearby
            or any(bili_publication_context(row["文字"]) for row in chat[-4:])
            or any(bili_publication_context(row) for row in self._recent_commands((principal, room))[-2:])):
        return "这条图文是要发到 B 站吗？如果是，可以说「发个 B 站动态」。"
    if self.pending.peek(actor, room) != before:
        return "本次发布要求已变化或过期。"
    self._editable_bili_word_previews.pop((actor, room), None)
    self.pending.issue(actor, room, "bili-dynamic-preparing", (message.event_id,))
    preparing = self.pending.peek(actor, room)
    used_observation = False

    def current():
        return (allowed() and self.pending.peek(actor, room) == preparing
                and (quote is None or quote.allowed())
                and all(verify() for _, verify in nearby)
                and all(verify() for verify in photo_guards)
                and (not used_observation or self._recent_publication_images.current(observation))
                and not (is_recalled and any(is_recalled(item) for item in photo_inputs)))

    if not await asyncio.to_thread(current):
        return "本次发布要求已变化或过期。"
    described = re.search(r"(?:画面描述|图片描述|图里内容|图中内容)\s*[：:]\s*\S", instruction)
    image_directed = bool(attachments and needs_image_observation(instruction))
    visual = bool(attachments and (not previous or message.media or recent or image_directed))
    packed = None
    fresh_observation = None
    platform = message.conversation.provider.platform
    if visual and refs and not described:
        vision = await publication_vision_provider(self.context, event.unified_msg_origin)
        if vision is not None:
            try:
                if previous and not (message.media or recent):
                    packed = await asyncio.to_thread(ledger.image_asset, principal, operation, version, prior[2][2])
                else:
                    packed = await publication_images(refs, platform, current)
            except (OSError, ValueError):
                self.pending.consume_latest(actor, room)
                return "未能读取选中的图片，请重新发送要使用的图片。"
            if packed is not None:
                fresh_observation = await observe_publication_images(vision, packed, current)
    if not await asyncio.to_thread(current):
        return "本次发布要求已变化或过期。"
    used_observation = bool(not fresh_observation and observation and self._recent_publication_images.current(observation))
    observed = observation.text if used_observation else fresh_observation
    missing_visual_evidence = visual and observed is None and not described
    if content_source != "none":
        if content_source == "explicit":
            sources = [url for url in URL.findall(instruction) if claims(url)]
        elif getattr(message, "reply_to", None):
            sources = [url for url in URL.findall(quote.text) if claims(url)] if quote else []
            card = event.get_extra("_ffa_verified_qq_quote_card")
            if not sources and card is not None and await asyncio.to_thread(card[1]):
                sources = [card[0]]
        else:
            recent_source = self._recent_bili_sources.get((*actor, room))
            recent_url = (recent_source[1] if recent_source and time.monotonic() - recent_source[0] < 600
                          else recent_history_source)
            sources = [recent_url] if recent_url else []
        source = resolve(sources[0]) if len(sources) == 1 else None
        if source is None and len(sources) == 1 and claims(sources[0]):
            from fat_fish.integrations.bili_shortlink import expand_bilibili_shortlink

            def may_expand():
                return current() and feature_enabled(self.chat_settings.read(), "webresearch", principal)

            if await asyncio.to_thread(may_expand):
                source = await expand_bilibili_shortlink(sources[0], may_expand)
        if source is None:
            self.pending.consume_latest(actor, room)
            return "请提供一个明确的 B 站链接，我需要公开来源才能起草。"
        if not await asyncio.to_thread(lambda: current() and feature_enabled(
                self.chat_settings.read(), "webresearch", principal)):
            return "请先在当前私聊开启联网，以核对动态引用的公开来源。"
        read = json.loads(await read_target(source.url, public_only=True))
        if read.get("authentication") != "anonymous" or read.get("status") not in {"partial", "complete"}:
            return "暂时无法核实公开来源，未生成或发送动态。"
        metadata = read.get("metadata") or {}
        evidence = {"来源": source.url, "标题": metadata.get("title"),
                    "正文或简介": str(read.get("text") or read.get("description") or "")[:1000],
                    "覆盖": read.get("coverage")}
        if sensitive_information(json.dumps(evidence, ensure_ascii=False)):
            return "该来源暂不适合用于公开动态。"
    if not await asyncio.to_thread(current):
        return "本次发布要求已变化或过期。"
    quoted_prose = referenced_publication_prose(instruction, quote.text if quote else "")
    from fat_fish.memory.reading_recall import active_refs, background, references

    bridge = getattr(self, "memory_bridge", None)
    reading_refs = {}
    prompt = evidence
    if previous:
        prior_refs = await asyncio.to_thread(ledger.reading_refs, principal, operation, version)
        if not all(active_refs(bridge, url, items) for url, items in prior_refs.items()):
            return "之前草稿的阅读依据已失效，请重新起草。"
    if bridge and content_source != "none" and not quoted_prose and not previous:
        hits = await bridge.related_readings(evidence["来源"], evidence["标题"], evidence["正文或简介"])
        if hits:
            reading_refs[evidence["来源"]] = references(hits)
            prompt = {**evidence, "可选对照": background(hits)}
    body = await generate_publication(self.context, event.unified_msg_origin, instruction, evidence=prompt,
                                      previous=previous["payload"]["body"] if previous and not (message.media or recent or missing_visual_evidence) else None,
                                      chat=() if image_directed or quoted_prose else chat, attachments=attachments,
                                      picture_observation=observed, picture_verified=fresh_observation is not None,
                                      missing_visual_evidence=missing_visual_evidence, referenced_prose=quoted_prose,
                                      platform="aiocqhttp" if message.conversation.provider.platform == "qq"
                                      else message.conversation.provider.platform, persona_id=persona_id)
    if not await asyncio.to_thread(current):
        return "本次发布要求已变化或过期。"
    if body is None:
        self.pending.consume_latest(actor, room)
        return "这次未能生成可用的动态草稿，请换一种说法再试。"
    receipt = await self._bili_publication_command(
        runtime, message, admission, args, event, generated=body, preparing=preparing,
        evidence=evidence, recent_images=recent or (refs if message.media else ()),
        prepared_images=packed, source_allowed=current, visual_notice=missing_visual_evidence,
        reading_refs=reading_refs,
    )
    preview = self.pending.peek(actor, room)
    expected = (message.event_id, 1) if previous is None else (operation, version + 1)
    if refs and preview and preview[1] == "bili-dynamic" and preview[2][:2] == expected:
        self._recent_publication_images.bind_draft(photo_scope, preview[2][:3], refs)
    return receipt


def queue_bili_publication_readback(self, runtime, message, operation, *, authorized, verify, receipt,
                                    delays=(2, 12)):
    if (self._stopping or operation in self._bili_publication_readbacks
            or len(self._bili_publication_readbacks) >= 4):
        return

    def allowed():
        return not self._stopping and authorized()

    async def deliver():
        from fat_fish.communication.model import Outgoing

        try:
            async with asyncio.timeout(45):
                for delay in delays:
                    await asyncio.sleep(delay)
                    if not await asyncio.to_thread(allowed):
                        return
                    if await verify() == "succeeded":
                        await runtime.send(message.sender, message.conversation, Outgoing(await self._notice(receipt)),
                                           "bili-publication-verified:" + operation, recheck=allowed)
                        return
        except (TimeoutError, ConnectionError, LookupError, OSError, ValueError) as error:
            logger.info("Bilibili publication follow-up deferred (%s)", type(error).__name__)

    task = asyncio.create_task(deliver())
    self._bili_publication_readbacks[operation] = task
    task.add_done_callback(lambda _: self._bili_publication_readbacks.pop(operation, None))


async def recover_bili_publication_readback(self, ledger):
    from fat_fish.external_platform.bili_dynamic_detail import WhalePublicDynamicReader
    from fat_fish.external_platform.dynamic_revision import DynamicRevision
    from fat_fish.tasks.owner_reads import OwnerReadTasks

    account = os.getenv("FFA_BILI_BOT_UID")
    if self._stopping or not re.fullmatch(r"[1-9][0-9]{0,31}", account or ""):
        return
    runtime = self.communication()
    rows = await asyncio.to_thread(ledger.recoverable_manual_readbacks, account)
    for operation, principal, version, digest, kind, room, sender, native_id, scope in rows:
        if operation in self._bili_publication_readbacks or len(self._bili_publication_readbacks) >= 4:
            continue
        try:
            message = OwnerReadTasks._source_message({"room": room, "sender": sender, "message": operation})
        except (ValueError, TypeError):
            continue
        mutating = kind in {"bilibili_dynamic_edit", "bilibili_dynamic_delete"}
        label = "bili-dynamic-revision" if mutating else "bili-dynamic"
        expected = sha256(key(label, principal, message.sender.storage_key, room).encode()).hexdigest()
        if message.conversation.kind is not ChatKind.PRIVATE or scope != expected:
            continue

        def allowed(message=message, principal=principal):
            current = runtime.authorize(message)
            return (not self._stopping and os.getenv("FFA_BILI_BOT_UID") == account and current is not None
                    and current.role == Role.OWNER and current.principal_id == principal)

        if not await asyncio.to_thread(allowed) or not re.fullmatch(r"[1-9][0-9]{0,31}", native_id):
            continue
        if mutating:
            cli = Path(os.getenv("FFA_BILI_WHALE_CLI") or "")
            if not cli.is_absolute() or cli.name != "bili.mjs" or not cli.is_file():
                continue
            reader = WhalePublicDynamicReader(cli.parent)
            service = DynamicRevision(ledger, reader.read_text_detail, None, account=account,
                                      read_image=reader.read_image)
            receipt = "已独立回读核验动态变更。"
        else:
            factory = self._bili_image_publication if kind == "bilibili_dynamic_image" else self._bili_text_publication
            service = factory(ledger, for_send=False, owner=principal)
            receipt = f"B 站公开动态已独立核验。https://www.bilibili.com/opus/{native_id}"
        if service is None or not await asyncio.to_thread(ledger.reserve_manual_recheck, operation):
            continue

        async def verify(service=service, principal=principal, operation=operation, version=version,
                         digest=digest, allowed=allowed):
            return await service.reconcile(principal, operation, version, digest, authorize=allowed)

        self._queue_bili_publication_readback(runtime, message, operation, authorized=allowed,
                                             verify=verify, receipt=receipt, delays=(0,))


async def bili_publication_command(self, runtime, message, admission, args, event, *, generated=None,
                                    preparing=None, evidence=None, confirmed=False, recent_images=(),
                                    preview_format=None, ignore_word_attachment=False, prepared_images=None,
                                    source_allowed=None, visual_notice=False, reading_refs=None):
    from fat_fish.external_platform.image_publication import MAX_PUBLICATION_IMAGES, image_group_description
    from fat_fish.external_platform.publication import PublicationStore
    from fat_fish.gateway.publication_image import publication_image, publication_images

    usage = "可以直接说「发一条动态，写写你读完这个视频的感想」。审阅预览后用 /confirm 发布。"
    principal = admission.principal_id
    actor = (principal, message.sender.storage_key)
    room = message.conversation.storage_key

    def is_owner():
        current = runtime.authorize(message)
        return current is not None and current.role == Role.OWNER and current.principal_id == principal

    def open_ledger():
        if not is_owner():
            raise PermissionError("Owner admission changed")
        return PublicationStore(self.path.with_name("ffa-external-operations.db"))

    operation = args[1] if len(args) > 1 else ""
    action = args[0] if args else ""
    receipt_scope = sha256(key("bili-dynamic", *actor, room).encode()).hexdigest()
    if action == "reconcile" and len(args) == 1 and not message.media:
        ledger = await asyncio.to_thread(open_ledger)
        latest = await asyncio.to_thread(
            ledger.scoped_submission, principal, receipt_scope, os.getenv("FFA_BILI_BOT_UID"),
        )
        if latest is None:
            return "当前私聊没有可核验的动态发布记录。"
        args = ("reconcile", *latest)
        operation = args[1]
    word_scope = (actor, room)
    if action in {"word", "import"} and len(args) == 1:
        latest = self.pending.peek(actor, room)
        if not is_owner():
            return usage
        if action == "word" and not message.media and latest and latest[1] == "bili-dynamic":
            operation, _, _, draft_evidence = latest[2]
            return await self._bili_publication_command(
                runtime, message, admission, ("preview", operation, "word"), event, evidence=draft_evidence)
        if action != "import" or event is None:
            return usage

        editable = self._editable_bili_word_previews.get(word_scope)
        if editable is None or editable[0] <= time.monotonic() or (latest and latest[1:3] != editable[1][1:3]):
            return "当前没有可导入的 Word 草稿，请先在原私聊生成 Word 预览。"
        operation, previous, digest, draft_evidence = editable[1][2]

        def still_current():
            current = self.pending.peek(actor, room)
            return (is_owner() and self._editable_bili_word_previews.get(word_scope) == editable
                    and editable[0] > time.monotonic()
                    and (current is None or current[1:3] == editable[1][1:3]))

        from fat_fish.gateway.publication_attachment import edited_publication_body

        try:
            body = await edited_publication_body(
                event, still_current, operation=operation, version=previous, digest=digest)
        except (OSError, PermissionError, ValueError, TimeoutError):
            return "未能读取当前版本的 Word 编辑稿。请发送肥鱼助手生成的 Word 文件，并附 /bili publish import。"
        if not still_current():
            return "草稿已变化或过期，请重新预览后修改。"
        return await self._bili_publication_command(
            runtime, message, admission, ("edit", operation, str(previous)), event, generated=body,
            evidence=draft_evidence, preview_format="word", ignore_word_attachment=True)
    if message.media and action not in {"draft", "edit"}:
        return usage
    if (action == "approve" or action == "send") and not confirmed:
        return "请审阅当前完整预览后直接发送 /confirm。"
    if action in {"send", "reconcile"} and len(args) == 4:
        ledger = await asyncio.to_thread(open_ledger)
        if action == "reconcile" and not await asyncio.to_thread(
                ledger.submission_scope_matches, principal, operation, receipt_scope):
            return "当前私聊没有可核验的动态发布记录。"
        kind = await asyncio.to_thread(ledger.operation_kind, principal, operation)
        image_operation = kind == "bilibili_dynamic_image"
        factory = self._bili_image_publication if image_operation else self._bili_text_publication
        service = factory(ledger, for_send=action == "send", owner=principal)
        if service is None:
            return "此实例尚未启用所需的 B 站动态能力。"
        version = int(args[2])
        method = service.dispatch_manual if action == "send" else service.reconcile
        options = {"receipt_scope": receipt_scope, "receipt_origin": (room, message.sender.subject)} if action == "send" else {}
        if image_operation and action == "send":
            options["content"] = await asyncio.to_thread(ledger.image_asset, principal, operation, version, args[3])
            options["defer_reconcile"] = True
            if event is not None:
                async def acknowledge_image_claim():
                    await self._send_command_receipt(
                        event, None, "已确认这版图文，正在准备发布。平台结果会另行回报。",
                        management=True, authorized=lambda: asyncio.to_thread(is_owner),
                    )

                options["on_claim"] = acknowledge_image_claim
        refs = await asyncio.to_thread(ledger.reading_refs, principal, operation, version) if action == "send" else {}

        def may_submit():
            from fat_fish.memory.reading_recall import active_refs

            return is_owner() and all(active_refs(self.memory_bridge, url, items) for url, items in refs.items())

        if refs and not await asyncio.to_thread(may_submit):
            return "阅读依据已失效，未提交动态，请重新起草。"
        status = await method(principal, operation, version, args[3], authorize=may_submit, **options)
        if action == "send" and status == "unknown" and await asyncio.to_thread(is_owner):
            from fat_fish.external_platform.bili_write_alarms import BiliWriteAlarms

            bot = os.getenv("FFA_BILI_BOT_UID")
            if bot and re.fullmatch(r"[1-9][0-9]{0,23}", bot):
                alarms = await asyncio.to_thread(BiliWriteAlarms, ledger.path)
                await asyncio.to_thread(alarms.record_unresolved, principal, bot, operation, version)
        if status == "succeeded" and await asyncio.to_thread(is_owner):
            verified = await asyncio.to_thread(ledger.verified_submission, principal, operation, int(args[2]), args[3])
            if (verified and verified[0].get("kind") != "bilibili_comment"
                    and verified[2] == os.getenv("FFA_BILI_BOT_UID")
                    and re.fullmatch(r"[1-9][0-9]{0,23}", verified[1])):
                return f"B 站公开动态已独立核验。https://www.bilibili.com/opus/{verified[1]}"
            return "尚无与当前动态版本匹配的已核验回执。"
        if status in {"accepted", "unknown"} and image_operation and await asyncio.to_thread(is_owner):
            pending = await asyncio.to_thread(ledger.pending_submission, principal, operation, version, args[3])
            if (pending and pending[2] == os.getenv("FFA_BILI_BOT_UID")
                    and re.fullmatch(r"[1-9][0-9]{0,23}", pending[1])):
                link = f"https://www.bilibili.com/opus/{pending[1]}"
                if action == "send":
                    def may_recheck():
                        return is_owner() and os.getenv("FFA_BILI_BOT_UID") == pending[2]

                    self._queue_bili_publication_readback(
                        runtime, message, operation, authorized=may_recheck,
                        verify=lambda: service.reconcile(principal, operation, version, args[3],
                                                          authorize=may_recheck),
                        receipt=f"B 站图文动态已独立核验。{link}",
                    )
                return f"B 站已返回图文动态链接，公开图文仍待核验。{link}"
            stages = await asyncio.to_thread(ledger.image_dispatch_stages, principal, operation, version, args[3])
            if stages == ("upload",):
                return "素材上传已放行，动态创建尚未放行。原操作待核对。"
            if stages == ("upload", "create"):
                return "动态创建已放行，尚未取得平台动态编号。原操作不会重发。"
        if status == "unknown" and not image_operation and await asyncio.to_thread(
                ledger.manual_submission_released, principal, operation, version, args[3]):
            pending = await asyncio.to_thread(ledger.pending_submission, principal, operation, version, args[3])
            if pending and pending[2] == os.getenv("FFA_BILI_BOT_UID"):
                return "B 站已返回动态编号，公开状态待核验。可用 /bili publish reconcile 核验。"
            return "动态已获准提交，尚未收到平台回执。可用 /bili publish reconcile 核验。"
        return {
            "not_submitted": "预检未提交。原操作不会重发。",
            "failed": "平台结果已核验为失败。",
            "unknown": "结果待核对。请使用 /bili publish reconcile 核验，原操作不会重发。",
        }.get(status, "当前版本没有可执行的有效确认或待核验记录。")
    if action == "draft" and (len(args) >= 2 or generated is not None):
        operation = message.event_id
        previous = 0
    elif action == "edit" and (len(args) >= 4 or (generated is not None and len(args) == 3)):
        previous = int(args[2])
        if previous < 1:
            return usage
    elif action != "preview" or len(args) not in {2, 3}:
        return usage
    format = preview_format or (args[2] if action == "preview" and len(args) == 3 else "pdf")
    if format not in {"pdf", "word", "text"}:
        return usage
    self._editable_bili_word_previews.pop(word_scope, None)
    if preparing is None:
        self.pending.issue(actor, room, "bili-dynamic-preparing", (message.event_id,))
        preparing = self.pending.peek(actor, room)

    def preview_allowed():
        return (is_owner() and self.pending.peek(actor, room) == preparing
                and (source_allowed is None or source_allowed()))

    attachment = prepared_images
    if recent_images or (message.media and not ignore_word_attachment):
        if (len(message.media) > MAX_PUBLICATION_IMAGES or any(media.kind != "image" for media in message.media)):
            return f"一次图文草稿最多 {MAX_PUBLICATION_IMAGES} 张图片，请将正文和图片放在同一条私聊消息。"
        try:
            platform = message.conversation.provider.platform
            if attachment is None:
                if recent_images:
                    attachment = await publication_images(recent_images, platform, preview_allowed)
                else:
                    attachment = await publication_image(event, platform, preview_allowed)
            if len(image_group_description(attachment)) != (len(recent_images) or len(message.media)):
                raise ValueError("Incomplete publication attachments")
        except PermissionError:
            raise
        except (TimeoutError, ImportError, OSError, ValueError):
            return "未能读取当前私聊的图片。请使用受支持的 PNG、JPEG 或 WebP 图片。"

    def prepare():
        if not preview_allowed():
            raise PermissionError("Publication request superseded")
        ledger = open_ledger()
        if action != "preview":
            # Keep the authenticated command's original prose and line breaks.
            body = generated if generated is not None else bili_plain_text(message.text.split(
                maxsplit=3 if action == "draft" else 5)[-1])
            if not body.strip() or len(body.encode()) > 1500:
                raise ValueError("Invalid publication body")
            document = {"body": body, "audience": "public", "media": [],
                        "account": os.getenv("FFA_BILI_BOT_UID")}
            attached = attachment
            if action == "edit":
                old = ledger.draft(principal, operation)
                if old is None or old["version"] != previous:
                    raise ValueError("Invalid publication version")
                if old["payload"].get("kind") == "bilibili_dynamic_image" and attached is None:
                    attached = ledger.image_asset(principal, operation, previous, old["digest"])
                    if attached is None:
                        raise ValueError("Publication image expired")
            if attached is not None:
                if not re.fullmatch(r"[1-9][0-9]{0,23}", document["account"] or ""):
                    raise ValueError("Bound Bilibili account missing")
                document.update(kind="bilibili_dynamic_image", media=image_group_description(attached))
            ledger.save(principal, operation, document, previous_version=previous, image=attached,
                        reading_refs=reading_refs)
        draft = ledger.draft(principal, operation)
        image = None
        if draft and draft["payload"].get("kind") == "bilibili_dynamic_image":
            image = ledger.image_asset(principal, operation, draft["version"], draft["digest"])
        return ledger, draft, image

    try:
        ledger, draft, image = await asyncio.to_thread(prepare)
    except ValueError:
        return "草稿正文、当前版本或素材不可用。图片到期后可用当前版本重新附图。"
    if draft is None:
        return "没有该发布草稿。"
    document = draft["payload"]
    shape = set(document) - {"account", "kind"}
    image_operation = document.get("kind") == "bilibili_dynamic_image"
    assets = image_group_description(image)
    if (shape != {"body", "audience", "media"} or document["audience"] != "public"
            or not isinstance(document["body"], str) or document.get("kind") not in {None, "bilibili_dynamic_image"}
            or (image_operation and (not assets or document["media"] != assets))
            or (not image_operation and document["media"] != [])):
        return "此会话无法完整预览该草稿的素材或受众。"
    version, digest = draft["version"], draft["digest"]
    title = "B 站动态完整图文预览（公开）" if image_operation else "B 站动态完整文本预览（公开，纯文本）"
    subtitle = "".join(f"素材 {number} · {asset['width']}×{asset['height']}\n"
                       for number, asset in enumerate(assets, 1))
    account = f"发布账号 UID {document['account']}\n" if document.get("account") else ""
    notice = "这次没能识别所选图片，先给出通用配文预览。\n" if visual_notice and image_operation else ""
    prefix = f"{title}\n{account}{subtitle}{notice}"
    suffix = ("\n\n请在 90 秒内明确同意发布或发送 /confirm。发送 /cancel 可取消。"
              "要修改可直接说「把这条动态改得更简短」。")
    if format == "word":
        suffix += "\n修改 Word 正文后，请在原私聊发回原文件名的文档。若改过文件名，可随文件附 /bili publish import。"
    elif format == "pdf":
        suffix += "\n如需可编辑的 Word 预览，发送 /bili publish word。"
    receipt = prefix + document["body"] + suffix
    options = {"image": image}
    if format == "word":
        from fat_fish.external_platform.publication_preview import WordPublicationBody

        options["editable"] = WordPublicationBody(operation, version, digest, prefix, document["body"], suffix)
    artifact = await self._deliver_publication_preview(runtime, message, event, format, receipt, preview_allowed,
                                                      **options)
    if artifact is None:
        return "未确认完整预览送达。请重新提出发布要求。"
    if (await asyncio.to_thread(preview_allowed)
            and await asyncio.to_thread(ledger.previewed, principal, operation, version, digest,
                                        artifact=artifact, refresh=action == "preview")
            and self.pending.peek(actor, room) == preparing):
        self.pending.issue(actor, room, "bili-dynamic", (operation, version, digest, evidence))
        self._remember_bili_preview_quote(actor, room, event, artifact, receipt)
        if artifact[0] == "word":
            self._editable_bili_word_previews[word_scope] = (time.monotonic() + 1800, self.pending.peek(actor, room))
            if len(self._editable_bili_word_previews) > 128:
                self._editable_bili_word_previews.popitem(last=False)
    return None


async def bili_dynamic_revision_command(self, runtime, message, admission, args, event, *, confirmed=False):
    from fat_fish.external_platform.bili_dynamic_detail import WhalePublicDynamicReader
    from fat_fish.external_platform.bili_dynamic_post import WhaleTextPublisher
    from fat_fish.external_platform.dynamic_revision import (
        DynamicRevision, DynamicRevisionStatus, revision_images, revision_preview_assets,
    )
    from fat_fish.external_platform.image_publication import image_group_description
    from fat_fish.external_platform.publication import PublicationStore
    from fat_fish.integrations.bilibili_read import resolve

    usage = ("/bili revise edit <动态链接> <新正文> 或 /bili revise delete <动态链接>。"
             "审阅完整预览后发送 /confirm，或 /cancel 取消。")
    action = args[0] if args else ""
    principal = admission.principal_id
    actor = (principal, message.sender.storage_key)
    room = message.conversation.storage_key
    if action in {"approve", "send"} and not confirmed:
        return "请审阅最新完整预览后直接发送 /confirm。"
    short_reconcile = action == "reconcile" and len(args) == 1
    if (len(args) < 2 and not short_reconcile) or message.media:
        return usage
    receipt_scope = sha256(key("bili-dynamic-revision", *actor, room).encode()).hexdigest()
    uid = os.getenv("FFA_BILI_BOT_UID") or ""
    cli = Path(os.getenv("FFA_BILI_WHALE_CLI") or "")
    enabled_flag = None
    preparing = None

    def authorized():
        current = runtime.authorize(message)
        return (current is not None and current.role == Role.OWNER and current.principal_id == principal
                and os.getenv("FFA_BILI_BOT_UID") == uid
                and (preparing is None or self.pending.peek(actor, room) == preparing)
                and (enabled_flag is None or os.getenv(enabled_flag) == "1"))

    if not await asyncio.to_thread(authorized):
        raise PermissionError("Dynamic revision owner or account changed")
    if not cli.is_absolute() or cli.name != "bili.mjs" or not cli.is_file():
        return "B 站连接尚未就绪，请检查肥鱼助手的 Bilibili 设置。"
    ledger = await asyncio.to_thread(PublicationStore, self.path.with_name("ffa-external-operations.db"))
    if short_reconcile:
        latest = await asyncio.to_thread(ledger.scoped_submission, principal, receipt_scope, uid)
        if latest is None:
            return "当前私聊没有可核验的动态变更记录。"
        args = ("reconcile", *latest)
    operation = args[1]
    if action == "reconcile" and not await asyncio.to_thread(
            ledger.submission_scope_matches, principal, operation, receipt_scope):
        return "当前私聊没有可核验的动态变更记录。"
    try:
        reader = WhalePublicDynamicReader(cli.parent)
        adapter = None
        if action == "send":
            active = await asyncio.to_thread(ledger.draft, principal, operation)
            kind = active["payload"].get("kind") if active else None
            enabled_flag = {"bilibili_dynamic_edit": "FFA_BILI_ENABLE_DYNAMIC_EDIT",
                            "bilibili_dynamic_delete": "FFA_BILI_ENABLE_DYNAMIC_DELETE"}.get(kind)
            if enabled_flag is None or os.getenv(enabled_flag) != "1":
                return "此实例尚未开启该动态变更，或没有可用草稿。"
            adapter = WhaleTextPublisher(cli.parent, os.getenv("FFA_BILI_WHALE_PROFILE_DIR") or "", uid,
                                         alarm_scope=(ledger.path, principal))
        service = DynamicRevision(ledger, reader.read_text_detail, adapter.revise if adapter is not None else None,
                                  account=uid, read_image=reader.read_image)
    except ValueError:
        return "B 站动态功能尚未就绪，请检查登录状态。"

    if action in {"send", "reconcile"} and len(args) == 4:
        invoke = service.dispatch if action == "send" else service.reconcile
        version, digest = int(args[2]), args[3]
        deleting = action == "send" and kind == "bilibili_dynamic_delete"
        options = {"defer_reconcile": True} if deleting else {}
        if action == "send":
            options.update(receipt_scope=receipt_scope, receipt_origin=(room, message.sender.subject))
        status = await invoke(principal, operation, version, digest, authorize=authorized, **options)
        if deleting and status in {DynamicRevisionStatus.ACCEPTED, DynamicRevisionStatus.UNKNOWN}:
            pending = await asyncio.to_thread(ledger.pending_submission, principal, operation, version, digest)
            if pending and pending[2] == uid:
                self._queue_bili_publication_readback(
                    runtime, message, operation, authorized=authorized,
                    verify=lambda: service.reconcile(principal, operation, version, digest, authorize=authorized),
                    receipt="B 站动态已删除，公开状态已独立核验。",
                )
            if status is DynamicRevisionStatus.UNKNOWN:
                return "删除请求的结果待核验，原操作不会重发。"
        return {
            DynamicRevisionStatus.SUCCEEDED: "已独立回读核验动态变更。",
            DynamicRevisionStatus.ACCEPTED: "B 站已接受删除请求，公开状态仍待核验。",
            DynamicRevisionStatus.NOT_SUBMITTED: "预检未提交。原操作不会重新发送。",
            DynamicRevisionStatus.UNKNOWN: "动态变更结果待核对。可用 /bili revise reconcile 核验。",
            DynamicRevisionStatus.TARGET_PENDING: "这条动态的上一次变更仍待核验。本次操作未提交。",
        }.get(status, "当前版本没有有效的变更审批。")

    self.pending.issue(actor, room, "bili-dynamic-preparing", (message.event_id,))
    preparing = self.pending.peek(actor, room)
    preview_format = "pdf"
    if action == "edit" and len(args) >= 3:
        reference = resolve(operation)
        if reference is None or reference.kind != "dynamic":
            return "请输入肥鱼助手已发布的公开动态链接（纯文字或 1–3 张配图）与新正文。"
        operation = message.event_id
        body = bili_plain_text(message.text.split(maxsplit=4)[-1])
        try:
            await service.prepare_edit(principal, operation, reference.native_id, body, authorize=authorized)
        except (OSError, ValueError):
            return "无法验证原动态的所有者或完整正文，或新正文没有实质变化。"
    elif action == "delete" and len(args) == 2 and not message.media:
        reference = resolve(operation)
        if reference is None or reference.kind != "dynamic":
            return "请输入肥鱼助手已发布的公开动态链接（纯文字或 1–3 张配图）。"
        operation = message.event_id
        try:
            await service.prepare_delete(principal, operation, reference.native_id, authorize=authorized)
        except (OSError, ValueError):
            return "无法验证待删除动态的所有者或完整正文。"
    elif action == "update" and len(args) >= 4 and not message.media:
        current = await asyncio.to_thread(ledger.draft, principal, operation)
        if not current or current["payload"].get("kind") != "bilibili_dynamic_edit":
            return "没有可修改的动态编辑草稿。"
        previous = int(args[2])
        if previous < 1:
            return usage
        body = bili_plain_text(message.text.split(maxsplit=4)[-1])
        try:
            await service.prepare_edit(principal, operation, current["payload"]["target"], body,
                                       authorize=authorized, previous_version=previous)
        except (OSError, ValueError):
            return "编辑草稿版本或源动态已有变化，未生成新预览。"
    elif action == "preview" and len(args) in {2, 3}:
        if len(args) == 3:
            preview_format = args[2]
    else:
        return usage
    if preview_format not in {"pdf", "word", "text"}:
        return usage
    draft = await asyncio.to_thread(ledger.draft, principal, operation)
    if (not draft or draft["payload"].get("kind") not in {"bilibili_dynamic_edit", "bilibili_dynamic_delete"}
            or draft["payload"].get("account") != uid):
        return "没有该账号的当前变更草稿。"
    document = draft["payload"]
    version, digest = draft["version"], draft["digest"]
    deleting = document["kind"] == "bilibili_dynamic_delete"
    operation_name = "删除" if deleting else "编辑"
    revised_text = "" if deleting else f"\n新正文\n{document['body']}\n"
    image = None
    image_note = ""
    originals = revision_images(document)
    if originals:
        image = await asyncio.to_thread(ledger.image_asset, principal, operation, version, digest)
        if image_group_description(image) != revision_preview_assets(document):
            return "原图预览已经不可用，需重新从原动态发起变更。"
        effect = "将随动态删除" if deleting else "编辑后原样保留"
        dimensions = "、".join(f"{item['width']}×{item['height']}" for item in originals)
        image_note = f"原图 {len(originals)} 张（{dimensions}） · {effect}\n"
    confirmation = ("请在 90 秒内明确同意删除或发送 /confirm。发送 /cancel 可取消。"
                    if deleting else "请在 90 秒内发送 /confirm 执行，或 /cancel 取消。")
    preview = (f"{operation_name}已发布的 B 站公开动态\n"
               f"https://www.bilibili.com/opus/{document['target']}\n发布账号 UID {uid}\n{image_note}"
               f"原正文\n{document['previous_body']}\n{revised_text}\n"
               + confirmation)
    artifact = await self._deliver_publication_preview(runtime, message, event, preview_format, preview, authorized,
                                                      image=image)
    if artifact is None:
        return "未确认完整变更预览送达。请重新提出动态变更要求。"
    if (await asyncio.to_thread(authorized)
            and await asyncio.to_thread(ledger.previewed, principal, operation, version, digest, artifact=artifact)
            and self.pending.peek(actor, room) == preparing):
        self.pending.issue(actor, room, "bili-dynamic-revision", (operation, version, digest, None))
        if deleting:
            self._remember_bili_preview_quote(actor, room, event, artifact, preview)
    return None


async def deliver_publication_preview(self, runtime, message, event, format, receipt, is_owner, *,
                                       image=None, editable=None):
    import hashlib
    from tempfile import TemporaryDirectory

    from fat_fish.communication.model import Media, Outgoing
    from fat_fish.external_platform.image_publication import unpack_images
    from fat_fish.external_platform.publication_preview import PREVIEW_MIME, render_publication_preview

    room = message.conversation
    record_native = getattr(event, "set_extra", None)
    if record_native is not None:
        record_native("_ffa_bili_preview_native_id", None)
    slot = getattr(runtime, "connections", {}).get(getattr(room, "provider", None))
    if format != "text" and slot is not None and Capability.FILE in slot.provider.capabilities:
        with TemporaryDirectory(prefix="ffa-bili-preview-", dir=self.path.parent) as folder:
            try:
                options = {} if image is None else {"image": image}
                if editable is not None:
                    options["editable"] = editable
                path = await asyncio.to_thread(render_publication_preview, folder, receipt, format, **options)
                preview_sha = hashlib.sha256(path.read_bytes()).hexdigest()
            except (ImportError, OSError, ValueError) as exc:
                logger.info("FFA publication file preview unavailable (%s)", type(exc).__name__)
            else:
                media = Media("file", str(path), PREVIEW_MIME[format], path.name)

                def remember_file_preview(receipt):
                    if record_native is not None:
                        record_native("_ffa_bili_preview_native_id", receipt.message_id)

                try:
                    confirmed = await runtime.send(
                        message.sender, room, Outgoing("", (media,)),
                        "bili-preview:" + message.event_id, recheck=is_owner, after_submit=remember_file_preview,
                    )
                except (LookupError, OSError, PermissionError, ValueError, RuntimeError) as exc:
                    logger.info("FFA publication file preview not confirmed (%s)", type(exc).__name__)
                    return None
                return (format, preview_sha) if confirmed else None
    if image is not None:
        if slot is None or Capability.IMAGE not in slot.provider.capabilities:
            return None
        with TemporaryDirectory(prefix="ffa-bili-image-preview-", dir=self.path.parent) as folder:
            images = unpack_images(image)
            if not images:
                return None
            media = []
            for number, picture in enumerate(images, 1):
                path = Path(folder) / f"approved-{number}.png"
                await asyncio.to_thread(path.write_bytes, picture)
                media.append(Media("image", str(path), "image/png", path.name))
            try:
                confirmed = await runtime.send(
                    message.sender, room, Outgoing(receipt, tuple(media)),
                    "bili-preview:" + message.event_id, recheck=is_owner,
                )
            except (LookupError, OSError, PermissionError, ValueError, RuntimeError) as exc:
                logger.info("FFA publication image preview not confirmed (%s)", type(exc).__name__)
                return None
            return ("text", hashlib.sha256(receipt.encode() + b"\0" + image).hexdigest()) if confirmed else None
    def remember_native_preview(response):
        data = response.get("data", response) if isinstance(response, dict) else {}
        native_id = data.get("message_id") if isinstance(data, dict) else None
        if isinstance(native_id, (str, int)) and not isinstance(native_id, bool) and 0 < len(str(native_id)) <= 128:
            event.set_extra("_ffa_bili_preview_native_id", str(native_id))

    if await self._send_command_receipt(
            event, None, receipt, management=True, authorized=lambda: asyncio.to_thread(is_owner),
            on_reply=remember_native_preview) == "submitted":
        return "text", hashlib.sha256(receipt.encode()).hexdigest()
    return None


def bili_image_publication(ledger, *, for_send, owner=None):
    return bili_publication_service(ledger, for_send=for_send, image=True, owner=owner)


def bili_text_publication(ledger, *, for_send, owner=None):
    return bili_publication_service(ledger, for_send=for_send, image=False, owner=owner)


def bili_publication_service(ledger, *, for_send, image, owner=None):
    from fat_fish.external_platform.bili_dynamic_detail import WhalePublicDynamicReader
    from fat_fish.external_platform.bili_dynamic_post import WhaleTextPublisher
    from fat_fish.external_platform.image_publication import ImagePublication
    from fat_fish.external_platform.text_publication import TextPublication

    flag = "FFA_BILI_ENABLE_IMAGE_PUBLICATION" if image else "FFA_BILI_ENABLE_TEXT_PUBLICATION"
    if for_send and os.getenv(flag) != "1":
        return None
    cli = Path(os.getenv("FFA_BILI_WHALE_CLI") or "")
    uid = os.getenv("FFA_BILI_BOT_UID") or ""
    try:
        if not cli.is_absolute() or cli.name != "bili.mjs" or not cli.is_file():
            return None
        reader = WhalePublicDynamicReader(cli.parent)
        publisher = None
        if for_send:
            alarm_scope = (ledger.path, owner) if owner is not None else None
            publisher = WhaleTextPublisher(cli.parent, os.getenv("FFA_BILI_WHALE_PROFILE_DIR") or "", uid,
                                           alarm_scope=alarm_scope)
        if image:
            return ImagePublication(ledger, publisher.submit_image if publisher else None, reader.read_image_detail, uid,
                                    submit_images_checked=publisher.submit_images if publisher else None)
        return TextPublication(ledger, publisher.submit if publisher else None, reader.read_text_detail, uid)
    except ValueError:
        return None


def bili_daily_policy(self, runtime, message, principal, args, *, result_event=None):
    from datetime import datetime, time as daytime, timedelta
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    from fat_fish.external_platform.publication import PublicationStore

    def is_owner():
        current = runtime.authorize(message)
        return current is not None and current.role == Role.OWNER and current.principal_id == principal

    if not is_owner():
        raise PermissionError("Owner admission changed")
    ledger = PublicationStore(self.path.with_name("ffa-external-operations.db"))
    usage = "日总结设置未保存。\n" + bili_help(True, True, "policy")
    try:
        args = expand_schedule("policy", args, ledger.clock())
    except (ValueError, OverflowError, OSError):
        return usage
    timing = "at" if args[:1] == ("at",) else "window"
    interval = 1
    if timing == "at":
        if len(args) not in {5, 6, 7} or not re.fullmatch(r"[0-9]{2}:[0-9]{2}", args[2]):
            return usage
        try:
            starts = datetime.combine(datetime.today(), daytime.fromisoformat(args[2]))
            end = starts + timedelta(minutes=5)
            interval = int(args[6]) if len(args) == 7 else 1
            if not 1 <= interval <= 31:
                return usage
        except ValueError:
            return usage
        quota = args[5] if len(args) >= 6 and interval == 1 else "1"
        stop = end.strftime("%H:%M") if end.date() == starts.date() else ""
        args = ("on", args[1], args[3], args[4], quota, args[2], stop)
    if args == ("off",):
        ledger.configure_daily(principal, authorize_owner=is_owner)
        return settings_reply(result_event, "B 站自主日总结授权已关闭。", applied=True)
    if len(args) in {4, 5, 6, 7} and args[0] == "on":
        modes = {"summary": ("summary",), "highlight": ("highlight",), "both": ("summary", "highlight")}
        try:
            expiry = parse_expiry(args[2], ledger.clock())
            optional = args[4:]
            quota = int(optional[0]) if len(optional) in {1, 3} else 1
            starts, stops = optional[-2:] if len(optional) >= 2 else ("21:00", "")
            if stops == "24:00":
                stops = ""
            if not re.fullmatch(r"[0-9]{2}:[0-9]{2}", starts):
                return usage
            daytime.fromisoformat(starts)
            if stops and (any(not re.fullmatch(r"[0-9]{2}:[0-9]{2}", value) for value in (starts, stops))
                          or daytime.fromisoformat(starts) >= daytime.fromisoformat(stops)):
                return usage
            bot = os.getenv("FFA_BILI_BOT_UID")
            schedule = {"account": bot, "room": message.conversation.storage_key, "sender": message.sender.subject,
                        "starts": starts, "stops": stops, "mode": timing} if bot else None
            if schedule is not None and interval > 1:
                schedule.update(interval_days=interval,
                                anchor=datetime.fromtimestamp(ledger.clock(), ZoneInfo(args[1])).date().isoformat())
            ledger.configure_daily(principal, authorize_owner=is_owner, timezone=args[1], expires=expiry,
                                   scopes=modes[args[3]], quota=quota, schedule=schedule)
            settings_reply(result_event, "", applied=True)
        except (KeyError, ZoneInfoNotFoundError, ValueError, OverflowError, OSError):
            return usage
    elif args:
        return usage
    state = ledger.daily_policy(principal)
    bot = os.getenv("FFA_BILI_BOT_UID")
    pending = ledger.unresolved_daily(principal, bot) if bot else None
    waiting = " 有待核对记录，可用 /bili policy reconcile 只读核验。" if pending else ""
    if bot and ledger.daily_frozen_on_other_account(principal, bot):
        waiting += " 先前的肥鱼助手账号有日总结待核对，请用原账号核验后再继续发布。"
    if bot and self.path.with_name("ffa-external-operations.db").exists():
        from fat_fish.external_platform.bili_write_alarms import BiliWriteAlarms

        advisories = BiliWriteAlarms(self.path.with_name("ffa-external-operations.db")).current(
            principal, bot, authorize=is_owner)
        if advisories:
            waiting += "\n" + "\n".join(advisories)
    if state is None or not state["enabled"]:
        return "B 站自主日总结授权：关闭或已过期。" + waiting
    expires = format_expiry(state["expires"])
    scope_labels = {"summary": "汇总阅读", "highlight": "重点写一篇"}
    scopes = "、".join(scope_labels[scope] for scope in state["scopes"] if scope in scope_labels)
    schedule = state["schedule"]
    window = f"时段 {schedule['starts']}–{schedule['stops'] or '24:00'}。" if schedule else "尚未绑定可运行的账号时段。"
    if schedule and schedule.get("interval_days", 1) > 1:
        window += f"每 {schedule['interval_days']} 天一次。"
    return (f"B 站自主日总结授权：已配置，范围 {scopes}，"
            f"时区 {state['timezone']}，到期 {expires}，每日额度 {state['quota']}。{window}{waiting}")
