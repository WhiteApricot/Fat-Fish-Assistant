"""AstrBot ingress for registered communication providers."""
import asyncio
from dataclasses import dataclass, replace
from collections import OrderedDict, deque
from hashlib import sha256
import json
import logging
import os
import re
import secrets
import sqlite3
import sys
from pathlib import Path
import time
from contextlib import nullcontext
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fat_fish.external_platform.authorization_expiry import format_expiry, parse_expiry
from fat_fish.adapters.astrbot_communication import convert
from fat_fish.adapters.group_media import GroupMedia
from fat_fish.communication.model import Account, Capability, ChatKind, Conversation, MessageEvent, MessageRetraction, NotSubmitted, ProviderId, key
from fat_fish.communication.registry import ProviderContext, ProviderRegistry
from fat_fish.communication.onebot_inbox import InboxAdmission, OneBotInbox
from fat_fish.communication.runtime import CommunicationRuntime, IDENTITY_VERIFIED
from fat_fish.core.identity import IdentityDirectory, PlatformAccountAlreadyLinked, Role
from fat_fish.external_platform.bili_plain_text import bili_plain_text
from fat_fish.memory.experience import contains_secret, sensitive_information
from fat_fish.participation.participation import DEFAULT_COOLDOWN, Participation
from fat_fish.persona.chat_settings import ChatSettings, feature_enabled
from fat_fish.persona.persona_settings import effective_notes
from fat_fish.persona.persona_reply import management_reply, render, reply_segments
from fat_fish.commands.confirmation import PendingActions
from fat_fish.commands.agent_tool import ManagementTurn
from fat_fish.commands.bili_help import bili_help
from fat_fish.commands.bili_schedule import delivery_channel, expand_schedule
from fat_fish.commands.command_help import platform_help
from fat_fish.commands.registry import ROUTES, Command, CommandRegistry, is_lookup, platform_name
from fat_fish.reminders.dispatch import ReminderAccess
from fat_fish.memory.gateway_runtime import IDENTITY_DATABASE, GatewayMemory
from fat_fish.gateway.media_ingress import UnsupportedMedia, prepare_media
from fat_fish.gateway.publication_request import (
    explicit_publication_revision, generate_publication, publication_context,
)
from fat_fish.integrations.qq_bili_card import RecentCardReads
from fat_fish.integrations.text_files import release_attachments, upload_attachments
from fat_fish.integrations.voice_input import VOICE_UNAVAILABLE
from fat_fish.gateway.chat_turn import ChatTurns, Superseded
from fat_fish.gateway.reply_schedule import DEFAULT_REPLY_WINDOW, ReplySchedule, WEB_PROGRESS_TYPE


IDENTITY_REQUEST = re.compile(r"^/(owner|invite|link|unlink)(?:\s|$)", re.I)
logger = logging.getLogger(__name__)


@dataclass
class _DesktopSettingEvent:
    applied: bool = False
    code: str = "rejected"


def _settings_reply(event, message, *, applied=False, code="rejected"):
    if isinstance(event, _DesktopSettingEvent):
        event.applied, event.code = applied, "applied" if applied else code
    return message


@dataclass(frozen=True)
class _BiliPageContext:
    expires: float
    task_id: str
    source: MessageEvent
    digest: str
    delivered_at: float
    page: int
    count: int
    heading: str
    search_request: str
    failed: bool = False
    followups: tuple[MessageEvent, ...] = ()


@dataclass(frozen=True)
class _BiliPreviewContext:
    pending: tuple
    format: str
    native_id: str | None
    text_digests: tuple[str, ...]


class _ManagementEvent:
    """Expose a command view to existing handlers during a natural-language turn."""
    def __init__(self, event, message):
        self._event = event
        self.message_str = message.text
        self._extras = {"_ffa_message_event": message, "_ffa_natural": True}
        self.replies = []

    def __getattr__(self, name):
        return getattr(self._event, name)

    def set_extra(self, key, value):
        self._extras[key] = value

    def get_extra(self, key, default=None):
        if key in self._extras:
            return self._extras[key]
        return self._event.get_extra(key, default)

    def stop_event(self):
        pass

    async def send(self, result):
        text = result.get_plain_text() if hasattr(result, "get_plain_text") else result
        self.replies.append(text.removeprefix("【系统】"))


class PlatformGateway:
    def __init__(self, *, private, external_summarizer=None, external_dm=None):
        self.path = Path(private) / "instance-runtime"
        self.context = None
        self.reminders = None
        self._identity_cleanup_runner = None
        self._identity_cleanup_wake = asyncio.Event()
        self.memory_bridge = GatewayMemory(self)
        self.chat_settings = ChatSettings(self.path.with_name("ffa-chat-settings.json"))
        self.runtime = None
        self.registry = ProviderRegistry(self.path.with_name("ffa-communication.json"))
        self._stopping = False
        self._native_pipelines = set()
        self._discovery_replies = {}
        self._bili_publication_readbacks = {}
        self._bili_page_context = OrderedDict()
        self._onebot_inbox = OneBotInbox(self.path.parent)
        self._onebot_pending = set()
        self._onebot_recovery = None
        self.participation = Participation()
        from fat_fish.gateway.publication_image import RecentPublicationImages

        self.group_media = GroupMedia()
        self._recent_publication_images = RecentPublicationImages()
        self.participation.salt = secrets.token_hex(32)
        self.pending = PendingActions()
        self._recent_bili_sources = OrderedDict()
        self._qq_card_reads = RecentCardReads()
        self._bili_draft_quotes = OrderedDict()
        self._editable_bili_word_previews = OrderedDict()
        self._desktop_bili_settings_runner = None
        self._desktop_bili_owner_message = None
        self._desktop_bili_native_probe = 0.0
        self._desktop_owner_refresh = None
        self._desktop_label_refresh = {}
        self.commands = CommandRegistry({
            **dict.fromkeys(("persona", "privatepersona", "grouppersona", "globalpersona",
                             "personal", "websearch", "naturalcommand", "groupsettings"),
                            self._settings_command),
            "role": self._role_command,
            "globaladmin": self._role_command,
            "blacklist": self._role_command,
            "confirm": self._role_command,
            "cancel": self._role_command,
            "whitelist": self._room_command,
            "new": self._new_command,
            "bili": self._bili_command,
            "history": self._history_command,
            "help": self._help_command,
            "groupmode": self._group_mode_command,
            "undo": self._undo_command,
            "reminder": self._reminder_command,
            "memory": self._memory_command,
            "groupmemory": self._memory_command,
        })
        self._external_reads = None
        self._external_summarizer = external_summarizer
        self._external_dm = external_dm
        self._room_signatures = {}
        self._command_receipts = OrderedDict()
        self._reminder_undo = OrderedDict()
        self._admin_undo = OrderedDict()
        self.chat_turns = ChatTurns()

    async def render_reminder(self, room, principal, body):
        kind = "FriendMessage" if room.kind is ChatKind.PRIVATE else "GroupMessage"
        origin = f"{room.provider.instance}:{kind}:{room.thread}"
        group = room.storage_key if room.kind is ChatKind.GROUP else ""
        notes = effective_notes(self.chat_settings.read(), principal, group)
        reply = await render(self.context, origin, "aiocqhttp" if room.provider.platform == "qq" else room.provider.platform,
                             {"到期事项": body}, notes=notes,
                             instructions="用当前人格自然提醒用户现在该做什么。保留原事项，不添加新的任务或承诺。")
        if reply and body in reply:
            return reply
        from fat_fish.persona.private_persona import apply_affix

        return apply_affix("到时间啦，记得" + body, notes)

    @property
    def reminder_runtime(self):
        return self.communication()

    def _recent_commands(self, key):
        cutoff = time.monotonic() - 1800
        return [receipt for recorded, receipt in self._command_receipts.get(key, ()) if recorded > cutoff]

    def _followup_receipts(self, key, text, *, timed=False):
        now = time.monotonic()
        history = [(recorded, receipt) for recorded, receipt in self._command_receipts.get(key, ())
                   if recorded > now - 1800]
        receipts = [receipt for _, receipt in history]
        latest = [index for index, item in enumerate(receipts) if "正文已隐藏]" not in item][-2:]
        text = text.casefold()
        if (re.search(r"刚才|上一条|上一次|此前|之前|刚刚|\blast\b|\bprevious\b|\bjust now\b", text)
                and re.search(r"记忆.*(?:搜索|查询|查找)|(?:搜索|查询|查找).*记忆|\bmemory search\b", text)):
            memory = [index for index, item in enumerate(receipts) if item.startswith("memory search：")]
            if memory:
                # Preserve the redacted memory receipt for this explicit request without replacing the latest safe result.
                latest = sorted({memory[-1], *latest[-1:]})
        if timed:
            return [{"距本轮约几秒": int(now - history[index][0]), "回执": receipts[index]} for index in latest]
        return [receipts[index] for index in latest]

    def _record_command(self, key, words, result):
        name = words[0].removeprefix("/")
        registration = self.commands.registrations.get(name)
        if registration is None or name in {"history", "help"}:
            return
        label = name
        if len(words) > 1 and words[1] in registration.routes:
            label += " " + words[1]
        if name in {"memory", "groupmemory", "persona", "globalpersona", "privatepersona", "grouppersona"}:
            state = "操作已完成" if result.startswith("已") else "已返回结果"
            result = "[" + state + "，正文已隐藏]"
        self._append_program_receipt(key, label, result)

    def _record_program_receipt(self, principal, room, message):
        text = message if isinstance(message, str) else getattr(message, "text", None)
        if isinstance(principal, str) and principal and isinstance(text, str) and text.strip():
            self._append_program_receipt((principal, room.storage_key), "系统回执", text.removeprefix("【系统】"))

    def _append_program_receipt(self, key, label, result):
        if sensitive_information(result) or re.search(r"/(?:link|owner)\s+[A-Za-z0-9_-]{40,}", result, re.I):
            result = "[已返回回执，敏感正文已隐藏]"
        history = self._command_receipts.setdefault(key, deque(maxlen=16))
        history.append((time.monotonic(), f"{label}：{result[:1600]}"))
        self._command_receipts.move_to_end(key)
        if len(self._command_receipts) > 512:
            self._command_receipts.popitem(last=False)

    async def _participate(self, message, admission, event, *, context_only=False):
        room = message.conversation
        if room.kind != ChatKind.GROUP:
            return True
        directory = self.communication().identities
        signature = await asyncio.to_thread(directory.room_membership_signature, room)
        if context_only:
            runtime = self.communication()
            current = await asyncio.to_thread(runtime.permissions.conversation, message.sender, room)
            if current != admission or not runtime.accepts(message):
                return False
        if self._room_signatures.get(room.storage_key) != signature:
            self.participation.rooms.pop((room.storage_key, 0), None)
            self._room_signatures[room.storage_key] = signature
            if len(self._room_signatures) > 256:
                oldest = next(iter(self._room_signatures))
                self._room_signatures.pop(oldest)
                self.participation.rooms.pop((oldest, 0), None)
        if message.text.lstrip().startswith("/"):
            return room.bot in message.mentions
        original = event.get_extra("_ffa_original_input")
        text = original.text if original else event.message_str
        if event.get_extra("_ffa_material", False) or sensitive_information(text):
            return room.bot in message.mentions
        speaker = self.participation.label(room.storage_key, admission.principal_id)
        captured = self.participation.capture(room.storage_key, 0, speaker, text)
        def current_group():
            return (self.participation.rooms.get((room.storage_key, 0)) is captured
                    and directory.room_membership_signature(room) == signature)

        event.set_extra("_ffa_canonical_group_current", current_group)
        if admission.mode != "smart" or room.bot in message.mentions:
            event.set_extra("_ffa_canonical_group_context", self.participation.context(room.storage_key, 0))
            return True
        resolve_provider = getattr(self.context, "get_using_provider_async", None)
        try:
            provider = await resolve_provider(event.unified_msg_origin) if resolve_provider else None
        except (AttributeError, TypeError, RuntimeError, OSError):
            provider = None
        if provider is None:
            return False
        context = await self.participation.choose(room.storage_key, 0,
                                                  self.chat_settings.read().get("cooldowns", {}).get(room.storage_key, DEFAULT_COOLDOWN),
                                                  quote_context=event.get_extra("_ffa_quoted_context", ""),
                                                  provider=provider)
        if context and current_group():
            event.set_extra("_ffa_canonical_group_context", context)
            event.set_extra("_ffa_canonical_wake", True)
            return True
        return False

    def _record_group_reply(self, message, admission, event, text):
        room = message.conversation
        if (room.kind is not ChatKind.GROUP or admission.mode != "smart"
                or event.get_extra("_ffa_reply_is_command") or sensitive_information(text)):
            return
        current = event.get_extra("_ffa_canonical_group_current")
        if current is None or not current():
            return
        state = self.participation.capture(room.storage_key, 0, "__bot__", text or "[Bot已回复图片或其他内容]")
        state["reply_to"] = self.participation.label(room.storage_key, admission.principal_id)
        state["last"] = self.participation.clock()
        if not event.get_extra("_ffa_canonical_wake"):
            state["followups"] = 0

    def _start_external_reads(self):
        from fat_fish.tasks.owner_reads import OwnerReadTasks

        if self._stopping or os.getenv("FFA_BILI_RUNTIME_DISABLED") == "1":
            raise PermissionError("External platform runtime is disabled")
        if self._external_reads is None:
            from fat_fish.external_platform.autonomous_comments import AutonomousComments
            from fat_fish.external_platform.autonomous_favorites import AutonomousFavorites
            from fat_fish.external_platform.autonomous_likes import AutonomousLikes
            from fat_fish.external_platform.bili_public_text import ChatCoreBiliPublicText
            from fat_fish.external_platform.bili_reply_candidates import classify_reply_mention
            from fat_fish.external_platform.dsh_launcher import configured_dsh
            from fat_fish.external_platform.interaction_settings import InteractionSettings
            from fat_fish.persona.persona_reply import public_default_voice
            from fat_fish.tasks.recommendations import ScheduledRecommendations

            summarizer = self._external_summarizer
            if summarizer is None:
                try:
                    summarizer = configured_dsh(scratch_root=self.path.parent.resolve(),
                                                public_voice=lambda: public_default_voice(self.context))
                except ValueError:
                    logger.warning("FFA DSH launcher configuration is invalid")

            async def publication_experiences():
                from fat_fish.external_platform.publication import PublicationStore

                await self._recover_bili_discovery()
                ledger = await asyncio.to_thread(PublicationStore, operations)
                await self._recover_bili_publication_readback(ledger)
                await asyncio.to_thread(ledger.expire_image_assets)
                await self.memory_bridge.flush_publication_experiences(operations)

            async def classify_mention(message, proof):
                room = message.conversation
                if room.kind is not ChatKind.PRIVATE:
                    return None
                origin = f"{room.provider.instance}:FriendMessage:{room.thread}"
                return await classify_reply_mention(self.context, origin, proof)

            def public_text(message):
                room = message.conversation
                kind = "FriendMessage" if room.kind is ChatKind.PRIVATE else "GroupMessage"
                origin = f"{room.provider.instance}:{kind}:{room.thread}"
                platform = "aiocqhttp" if room.provider.platform == "qq" else room.provider.platform
                return ChatCoreBiliPublicText(self.context, origin, platform)

            operations = self.path.with_name("ffa-external-operations.db")
            interaction_settings = InteractionSettings(self.path.with_name("ffa-external-policy.db"))
            comments = AutonomousComments(operations, interaction_settings, runtime=self.communication)
            likes = AutonomousLikes(operations, interaction_settings)
            favorites = AutonomousFavorites(operations, interaction_settings)
            manager = getattr(getattr(self, "context", None), "provider_manager", None)
            self._external_reads = OwnerReadTasks(self.path.with_name("ffa-external-reads.db"),
                                                  self.communication, self.chat_settings.read,
                                                  summarizer=summarizer,
                                                  memory_handoff=self.memory_bridge.exploration_completed,
                                                  maintenance=publication_experiences, autonomous_comments=comments,
                                                  autonomous_likes=likes, autonomous_favorites=favorites,
                                                  vision_provider=getattr(manager, "get_provider_by_id", None),
                                                  dm_revision=self._bili_read_dm_revision,
                                                  learn_interests=self.chat_settings.learn_assistant_interests,
                                                  card_indexed=self.memory_bridge.card_indexed,
                                                  lookup_public_card=self.memory_bridge.public_bili_card,
                                                  mention_classifier=classify_mention,
                                                  public_text=public_text,
                                                  card_requester=lambda rt, msg, actor: self._share_actor(rt, msg, actor).role.value
                                                  in {"owner", "admitted"})
            self.memory_bridge.requested_card = self._external_reads.requested_card
            self._external_reads.daily_summary = self._daily_summaries(self._external_reads)
            self._external_reads.recommendations = ScheduledRecommendations(
                self._external_reads, self.memory_bridge,
                lambda runtime, message, principal: not self._stopping
                and self._share_actor(runtime, message, principal).may_recommend,
                dispatch_external=self._dispatch_scheduled_bili_share,
            )
        self._external_reads.scheduler.start()
        return self._external_reads

    def _daily_summaries(self, tasks):
        from fat_fish.external_platform.bili_dynamic_post import public_write_gap_seconds
        from fat_fish.external_platform.publication import PublicationStore
        from fat_fish.tasks.daily_summaries import DailySummaries

        if os.getenv("FFA_BILI_ENABLE_TEXT_PUBLICATION") != "1":
            return None
        ledger = PublicationStore(self.path.with_name("ffa-external-operations.db"))

        def owner():
            directory = self.communication().identities
            account = directory.owner_account()
            return directory.principal_id(account) if account is not None else None

        def authorized(principal, schedule):
            seed = {"room": schedule["room"], "sender": schedule["sender"], "message": "daily-summary"}
            return (not self._stopping and tasks.authorized(tasks._source_message(seed), principal, require_web=False)
                    and os.getenv("FFA_BILI_ENABLE_TEXT_PUBLICATION") == "1")

        async def draft(schedule, scope, readings):
            from fat_fish.gateway.publication_request import generate_daily_reflection

            seed = {"room": schedule["room"], "sender": schedule["sender"], "message": "daily-summary"}
            room = tasks._source_message(seed).conversation
            origin = f"{room.provider.instance}:FriendMessage:{room.thread}"
            platform = "aiocqhttp" if room.provider.platform == "qq" else room.provider.platform
            return await generate_daily_reflection(self.context, origin, scope, readings, platform=platform)

        return DailySummaries(tasks.store, ledger, bot=lambda: os.getenv("FFA_BILI_BOT_UID"),
                              owner=owner, authorize=authorized, memory=self.memory_bridge, draft=draft,
                              publication=lambda: self._bili_text_publication(ledger, for_send=True, owner=owner()),
                              write_gap_seconds=lambda: public_write_gap_seconds(
                                  os.getenv("FFA_BILI_WHALE_PROFILE_DIR")))

    @staticmethod
    def _format_bili_discovery(snapshot):
        from fat_fish.external_platform.bili_search import (
            format_search_result, format_video_candidates, search_failure_message,
        )

        result = snapshot["result"]
        if snapshot.get("purpose") == "exploration":
            return PlatformGateway._format_bili_task_status(snapshot)
        if not result:
            return {
                "queued": "查询正在排队。",
                "leased": "查询正在进行。",
                "cancelling": "正在取消查询。",
                "cancelled": "查询已取消。",
                "expired": "这次查询已过期。",
            }.get(snapshot["state"], "暂时没有可展示的查询结果。")
        if result.get("purpose") == "chat_media":
            from fat_fish.integrations.web_search import format_bili_chat_media

            return format_bili_chat_media(result)
        if result.get("status") == "related":
            return format_video_candidates(result["items"], "B 站相关视频候选\n来源：" + result["anchor"])
        if result.get("creator"):
            from fat_fish.external_platform.bili_creator_activity import format_creator_activity

            return format_creator_activity(result)
        return format_search_result(result) or search_failure_message(result.get("error"))

    @staticmethod
    def _format_bili_task_status(snapshot):
        state = snapshot["state"]
        result = snapshot["result"] or {}
        exploration = snapshot.get("purpose") == "exploration"
        subject = "探索" if exploration else "任务"
        if result.get("reason") == "waiting_for_verified_teardown":
            return f"{subject}正在等待上一项处理结束。"
        pending = {"queued": "正在排队", "leased": "正在处理", "cancelling": "正在取消",
                   "cancelled": "已取消", "expired": "已过期"}
        if state in pending:
            return f"{subject}{pending[state]}。"
        kind = result.get("status")
        if kind == "empty_page" and not result.get("creator"):
            return "本页没有可展示的结果。"
        if result.get("creator") or kind in {"related", "candidates"}:
            return PlatformGateway._format_bili_discovery({**snapshot, "purpose": None})
        if result.get("purpose") == "chat_media":
            from fat_fish.integrations.web_search import format_bili_chat_media

            return format_bili_chat_media(result)

        def safe_text(value, limit):
            if not isinstance(value, str) or sensitive_information(value):
                return ""
            return bili_plain_text(value).strip()[:limit]

        def content_summary(item):
            summary = item.get("summary") or {}
            if summary.get("status") == "generated" and isinstance(summary.get("text"), str):
                first_line = next((line.strip() for line in summary["text"].splitlines() if line.strip()), "")
                return safe_text(re.sub(r"^内容概括[：:]\s*", "", first_line), 800)
            return safe_text(item.get("text"), 400)

        if kind == "batch_complete":
            items = result.get("items", [])[:6]
            if result.get("recommendation_review"):
                relevant = sum((item.get("summary") or {}).get("recommendation_eligible") is True for item in items)
                if not relevant:
                    return "本轮探索结束，没有找到能确认符合你兴趣的候选。"
                lines = [f"本轮探索找到 {relevant} 条符合你兴趣的候选。"]
                for item in items:
                    preview = safe_text(item.get("recommendation_preview"), 130)
                    title = safe_text((item.get("metadata") or {}).get("title"), 80)
                    if preview:
                        lines.append(f"《{title}》\n{preview}" if title else preview)
                if len(lines) == 1:
                    lines.append("推荐请在你设置的渠道查看。")
                return "\n\n".join(lines)
            lines = []
            for item in items:
                title = safe_text((item.get("metadata") or {}).get("title"), 80)
                summary = content_summary(item)
                source = (item.get("source") or {}).get("url")
                if title:
                    lines.append(f"《{title}》")
                if summary:
                    lines.append(summary)
                if isinstance(source, str) and re.fullmatch(r"https://www\.bilibili\.com/video/BV[0-9A-Za-z]{10}", source):
                    lines.append(source)
            return "\n".join(lines)[:1600] or "这次没找到有内容可以聊的视频。"

        from fat_fish.integrations.bilibili_read import BILI_READ_FAILURES

        reasons = {
            "B 站暂时限制了读取。": BILI_READ_FAILURES["rate_limited"],
            "无法核实这个内容的创作者。": "暂时无法确认这条内容的作者。",
            "exploration_platform_restricted": BILI_READ_FAILURES["rate_limited"],
            "no_public_subtitle_catalog": "候选没有可读取的公开字幕，本次没有记录为已读。",
            "candidates_exceed_read_budget": "候选超出了本次可用的阅读范围。",
            "subtitle_catalog_blocked": "B 站暂时限制了字幕读取。",
            "subtitle_catalog_unavailable": "暂时无法核实公开字幕。",
            "exploration_evidence_unavailable": "没有取得足够的公开视频资料。",
            "source_already_explored": "这条内容已经读过，或正在探索。",
            "video_views_too_low": "这条视频播放量不足 300，暂不纳入探索。仍可直接问我视频讲了什么。",
            "video_views_unavailable": "暂时无法核实这条视频的播放量。仍可直接请求阅读。",
            "already_recommended": "这条视频已推荐过，或正在核对送达结果。",
            "no_new_candidate": "没有找到符合本轮条件的新视频。探索会跳过已读视频和播放量不足 300 的视频。",
            "no_suitable_candidate": "没有找到合适的公开内容。",
            "invalid_choice": "没有找到可核验的候选。",
            "runtime_unavailable": "DeepSeek Harness 的阅读功能暂不可用。",
            "timeout": "本次处理超时。",
            "revoked": "当前授权已变化。",
        }
        raw_reason = result.get("reason")
        reason = reasons.get(raw_reason, "") if isinstance(raw_reason, str) else ""
        if (not reason and isinstance(raw_reason, str) and re.match(r"[\u4e00-\u9fff]", raw_reason)
                and not any(mark in raw_reason for mark in ("{", "}", "\n", "\r"))):
            reason = safe_text(raw_reason, 160)
        if kind in {"skipped", "paused", "revoked"}:
            label = {"skipped": "已跳过", "paused": "已暂停", "revoked": "因授权变化停止"}[kind]
            return f"本次{subject}{label}。" + reason
        if state == "failed" or kind == "unavailable":
            return f"{subject}未完成。" + (reason or "暂时没有取得可用资料。")
        labels = {"partial": "已取得部分资料", "complete": "已完成读取", "screenshot": "已取得截图",
                  "present": "已在收藏夹中", "absent": "不在收藏夹中",
                  "track_unavailable": "没有可用的字幕轨道", "empty_window": "该时间段没有字幕"}
        title = safe_text((result.get("metadata") or {}).get("title"), 100)
        if exploration and kind in {"partial", "complete"}:
            from fat_fish.integrations.bilibili_read import resolve

            summary = safe_text(result.get("recommendation_preview"), 130) or content_summary(result)
            if not summary:
                return reason or "这次没读到足够的内容，暂时说不上它讲了什么。"
            lines = [f"《{title}》", summary] if title else [summary]
            source = (result.get("source") or {}).get("url")
            if isinstance(source, str) and (reference := resolve(source)) and reference.url == source:
                lines.append(source)
            return "\n".join(lines)
        lines = [f"{subject}{labels.get(kind, '已完成')}。" + (f"《{title}》" if title else "")]
        if kind == "tracks_listed":
            codes = [item for item in result.get("available_languages", ())[:24]
                     if isinstance(item, str) and re.fullmatch(r"[A-Za-z0-9-]{1,24}", item)]
            lines.append("可用字幕语种：" + ("、".join(codes) if codes else "暂无") + "。")
        summary = result.get("summary") or {}
        if excerpt := safe_text(summary.get("text") if summary.get("status") == "generated" else result.get("text"), 800):
            lines.append(excerpt)
        for item in result.get("items", [])[:8]:
            if not isinstance(item, dict) or not (text := safe_text(item.get("text"), 170)):
                continue
            ident = item.get("id") or item.get("comment_id")
            suffix = f"（评论编号 {ident}）" if isinstance(ident, str) and re.fullmatch(r"[1-9][0-9]{0,31}", ident) else ""
            lines.append("· " + text + suffix)
        subtitles = result.get("subtitles") or {}
        for cue in subtitles.get("sample", [])[:8]:
            start, stop = cue.get("start_seconds"), cue.get("end_seconds")
            if (type(start) in {int, float} and type(stop) in {int, float} and 0 <= start <= stop <= 1_000_000
                    and (text := safe_text(cue.get("text"), 150))):
                lines.append(f"{start:g}–{stop:g} 秒　{text}")
        from fat_fish.integrations.bilibili_read import resolve

        source = (result.get("source") or {}).get("url")
        if isinstance(source, str) and (reference := resolve(source)) and reference.url == source:
            lines.append(reference.url)
        return "\n".join(lines)[:1600]

    @staticmethod
    def _bili_page_scope(message, principal):
        return principal, message.sender.storage_key, message.conversation.storage_key

    async def _bili_search_intent_chat(self, slot, message, event):
        native_filter = getattr(slot.provider, "filter_recalled_history", None)
        filter_recalled = (lambda rows: native_filter(message.conversation, (), rows)) if native_filter else None
        chat, _, _ = await publication_context(self.context, event.unified_msg_origin, filter_recalled=filter_recalled)
        return chat

    def _remember_bili_page(self, message, principal, task_id, snapshot, *, delivered=True):
        from fat_fish.external_platform.bili_search import RETRYABLE_SEARCH_ERRORS

        if message.conversation.kind is not ChatKind.PRIVATE:
            return
        scope = self._bili_page_scope(message, principal)
        result = snapshot.get("result") or {}
        seed = snapshot.get("seed") or {}
        failed = (snapshot["state"] == "failed" and result.get("error") in RETRYABLE_SEARCH_ERRORS
                  and isinstance(seed.get("search"), str))
        if result.get("status") == "empty_page":
            self._bili_page_context.pop(scope, None)
        if not failed and (snapshot["state"] != "succeeded" or result.get("status") != "candidates"
                           or not result.get("items")):
            return
        from fat_fish.gateway.quote_context import quote_text_digest

        text = "【系统】" + self._format_bili_discovery(snapshot)
        page = result.get("page", seed.get("search_page", 1))
        if type(page) is not int or page < 1:
            return
        previous = self._bili_page_context.get(scope)
        request = seed.get("search") if failed else message.text.strip()
        if not failed and previous is not None and page > 1:
            request = previous.search_request
        if sensitive_information(request):
            request = ""
        now = time.monotonic()
        self._bili_page_context[scope] = _BiliPageContext(
            expires=now + 300, task_id=task_id, source=message, digest=quote_text_digest(text) if delivered else "",
            delivered_at=now, page=page, count=len(result.get("items", ())), heading=text.splitlines()[0],
            search_request=request[:200], failed=failed)
        self._bili_page_context.move_to_end(scope)
        if len(self._bili_page_context) > 128:
            self._bili_page_context.popitem(last=False)

    async def _natural_bili_page(self, runtime, message, principal, event=None):
        from fat_fish.gateway.bili_search_intent import wants_bili_search_retry, wants_next_bili_page

        scope = self._bili_page_scope(message, principal)
        previous = self._bili_page_context.get(scope)
        if previous is None:
            return None
        if previous.expires <= time.monotonic():
            self._bili_page_context.pop(scope, None)
            return None
        def remember_followup():
            if self._bili_page_context.get(scope) is previous:
                self._bili_page_context[scope] = replace(previous, followups=(*previous.followups[-3:], message))

        text = message.text.strip()
        if event is None:
            return None
        if (message.media or not text or len(text) > 240 or text.startswith("/")
                or re.search(r"https?://|www\.", text, re.I)):
            remember_followup()
            return None
        slot = runtime.connections.get(message.conversation.provider)
        if slot is None:
            return None
        if message.reply_to:
            verify = getattr(slot.provider, "verify_private_bot_quote", None)
            if not previous.digest or verify is None or await verify(event, message) != (message.reply_to, previous.digest):
                remember_followup()
                return None
        recalled = getattr(slot.provider, "is_recalled", None)
        if recalled is not None and await asyncio.to_thread(recalled, previous.source):
            if self._bili_page_context.get(scope) is previous:
                self._bili_page_context.pop(scope, None)
            return None
        recent = previous.followups
        if recalled is not None:
            recent = await asyncio.to_thread(lambda: tuple(item for item in recent if not recalled(item)))
        chat = tuple(
            re.sub(r"https?://\S+|www\.\S+", "[链接]", item.text.strip(), flags=re.I)[:200]
            if item.text.strip() else "[附件]" for item in recent if not sensitive_information(item.text)
        )
        command_scope = (principal, message.conversation.storage_key)
        receipts = tuple(receipt for recorded, receipt in self._command_receipts.get(command_scope, ())
                         if recorded > previous.delivered_at and not receipt.startswith("bili search："))[-2:]
        classify = wants_bili_search_retry if previous.failed else wants_next_bili_page
        label = "搜索失败状态" if previous.failed else "已送达回执"
        if not await classify(
                self.context, event.unified_msg_origin, text,
                result={label: previous.heading, "搜索请求": previous.search_request,
                        "页码": previous.page, "候选数量": previous.count},
                chat=chat, receipts=receipts, quoted=bool(message.reply_to)):
            remember_followup()
            return None
        if recalled is not None and await asyncio.to_thread(recalled, previous.source):
            if self._bili_page_context.get(scope) is previous:
                self._bili_page_context.pop(scope, None)
            return None
        if previous.expires > time.monotonic() and self._bili_page_context.get(scope) is previous:
            if previous.failed:
                event.set_extra("_ffa_bili_retry_search", True)
            return previous.task_id
        return None

    @staticmethod
    def _capture_discovery_origin(runtime, message):
        room = message.conversation
        slot = runtime.connections.get(room.provider)
        if slot is None or not slot.enabled or room.kind is not ChatKind.PRIVATE:
            return None
        outbound = getattr(slot.provider, "outbound_origin", None)
        if outbound is None:
            return ""  # The provider can send to the verified room without a host origin.
        origin = outbound(room)
        expected = f"{room.provider.instance}:FriendMessage:{room.thread}"
        return origin if origin == expected else None

    async def _enqueue_bili_chat_media(self, runtime, message, principal, evidence, mode, allowed, *, timestamp=None):
        platform = message.conversation.provider.platform
        if mode == "screenshot":
            from fat_fish.external_platform.bili_media import media_tools_configured, screenshot_time_valid

            slot = runtime.connections.get(message.conversation.provider)
            if (platform not in {"qq", "lark"} or message.conversation.kind is not ChatKind.PRIVATE
                    or slot is None or not slot.enabled or Capability.IMAGE not in getattr(slot.provider, "capabilities", ())):
                return "当前会话无法接收截图，请在主人已认证的 QQ 或飞书私聊请求。"
            if evidence.get("authentication") != "anonymous":
                return "没有核实到此视频的公开播放资料，未安排截图。"
            metadata = evidence.get("metadata") or {}
            parts = metadata.get("parts")
            duration = metadata.get("duration_seconds")
            if isinstance(parts, list) and len(parts) > 1:
                return "这条视频有多个分 P，当前截图功能还不能选择分 P。"
            if type(duration) is int and duration > 90:
                return f"这条视频时长 {duration} 秒，超过当前截图支持的 90 秒上限。"
            if type(duration) is int and 1 <= duration <= 90 and not screenshot_time_valid(timestamp, duration):
                return f"这段视频时长 {duration} 秒，请指定播放范围内的时间点，例如「第 5 秒」。"
            if not await asyncio.to_thread(media_tools_configured):
                return "这台设备的本地抽帧环境尚未就绪，未安排截图。"
        revision = await asyncio.to_thread(self._bili_read_dm_revision, message, principal) if platform == "bilibili" else None
        origin = f"dm:{revision}" if revision is not None else self._capture_discovery_origin(runtime, message)
        if origin is None or (platform == "bilibili" and revision is None):
            return "原会话暂时无法接收异步精读结果。"
        if not await asyncio.to_thread(allowed):
            return "本轮视频读取权限已变化。"
        tasks = self._start_external_reads()
        try:
            options = {"timestamp": timestamp} if mode == "screenshot" else {}
            task = await asyncio.to_thread(tasks.submit_chat_media, message, principal, evidence,
                                           mode=mode, origin=origin, dm_revision=revision, authorize=allowed, **options)
        except PermissionError:
            return "本轮视频读取权限已变化。"
        except (LookupError, ValueError):
            if mode == "screenshot":
                return "没有核实到可用的公开分 P 和时长，未安排截图。"
            return "当前视频或精读环境不支持所请求的受控采样。"
        self._notify_bili_discovery(tasks, runtime, message, principal, task, auto=True)
        if mode == "screenshot":
            return "已安排截取这个时间点，截到的图片会发回这条私聊。"
        local_action = {"local-audio": "本地音频采样", "local-frames": "本地抽帧", "local-media": "本地抽帧和音频采样"}
        if mode in local_action:
            return f"已安排{local_action[mode]}，完成后在这里回报。"
        return "已安排已授权的公开样本分析，完成后在这里回报。"

    async def _recover_bili_discovery(self):
        if self._stopping or self._external_reads is None:
            return
        tasks = self._external_reads
        entries = await asyncio.to_thread(lambda: list(tasks.recoverable_discovery_replies()))
        runtime = self.communication()
        for task_id, message, principal in entries:
            if self._stopping or len(self._discovery_replies) >= 16:
                break
            self._notify_bili_discovery(tasks, runtime, message, principal, task_id, auto=True)

    def _notify_bili_discovery(self, tasks, runtime, message, principal, task_id, *, auto):
        tasks.scheduler.notify()
        if not auto:
            return False
        if task_id in self._discovery_replies:
            return True
        if len(self._discovery_replies) >= 16:
            return True  # The durable outbox will be picked up by maintenance.
        worker = asyncio.create_task(self._deliver_bili_discovery(tasks, runtime, message, principal, task_id))
        self._discovery_replies[task_id] = worker
        worker.add_done_callback(lambda _: self._discovery_replies.pop(task_id, None))
        return True

    async def _deliver_bili_discovery(self, tasks, runtime, message, principal, task_id):
        from fat_fish.communication.model import Outgoing

        target = message.conversation
        account = tasks._platform_account()
        operation = "bili-discovery:" + task_id
        store = tasks.store
        ingress_wait_until = None

        def permission_current():
            slot = runtime.connections.get(target.provider)
            recalled = getattr(slot.provider, "is_recalled", None) if slot else None
            return (account == tasks._platform_account() and tasks.authorized(message, principal)
                    and (recalled is None or not recalled(message)))

        def allowed():
            return (not self._stopping and permission_current()
                    and store.discovery_reply_origin(task_id) is not None)

        try:
            async with asyncio.timeout(1800):
                while not self._stopping:
                    origin = await asyncio.to_thread(store.discovery_reply_origin, task_id)
                    if origin is None:
                        return
                    slot = runtime.connections.get(target.provider)
                    if slot is None or not slot.enabled:
                        return  # Maintenance may resume once the verified adapter is available.
                    if not await asyncio.to_thread(permission_current):
                        await asyncio.to_thread(store.finish_discovery_reply, task_id)
                        return
                    status = await asyncio.to_thread(tasks.status, message, principal, task_id)
                    if not status or status["state"] in {"cancelled", "expired"}:
                        await asyncio.to_thread(store.finish_discovery_reply, task_id)
                        return
                    if status["state"] in {"succeeded", "failed"}:
                        if getattr(target.provider, "platform", None) == "bilibili":
                            settled = await self._deliver_bili_dm_read(runtime, message, principal, origin, status, allowed)
                            if settled is None:
                                if ingress_wait_until is None:
                                    ingress_wait_until = time.monotonic() + 10
                                if time.monotonic() < ingress_wait_until:
                                    await asyncio.sleep(1)
                                    continue
                            if settled:
                                await asyncio.to_thread(store.finish_discovery_reply, task_id)
                            return
                        from fat_fish.external_platform.bili_search import RETRYABLE_SEARCH_ERRORS

                        result = status.get("result") or {}
                        if result.get("error") in RETRYABLE_SEARCH_ERRORS:
                            latest = await asyncio.to_thread(tasks.latest_discovery, message, principal)
                            if latest and latest["id"] == task_id:
                                status = latest
                                self._remember_bili_page(message, principal, task_id, status, delivered=False)
                        if await asyncio.to_thread(runtime.outbound_state, target, operation) is not None:
                            await asyncio.to_thread(store.finish_discovery_reply, task_id)
                            return
                        if not await runtime.ready_for_push(target):
                            return
                        outbound = getattr(slot.provider, "outbound_origin", None)
                        if outbound is not None:
                            expected = f"{target.provider.instance}:FriendMessage:{target.thread}"
                            if origin != expected or outbound(target) not in {None, origin}:
                                return
                            if outbound(target) is None:
                                refresh = getattr(slot.provider, "refresh_delivery_access", None)
                                if refresh is not None:
                                    await refresh(message.sender, target, runtime.identities)
                                if not await asyncio.to_thread(permission_current):
                                    await asyncio.to_thread(store.finish_discovery_reply, task_id)
                                    return
                                slot.provider.observe(target, origin)
                        if result.get("status") == "screenshot":
                            delivered = await self._deliver_bili_screenshot(
                                runtime, tasks, message, principal, task_id, operation, result, allowed,
                            )
                        else:
                            text = self._format_bili_discovery(status)
                            reading_result = (status.get("purpose") == "exploration"
                                              and result.get("status") in {"complete", "partial", "batch_complete"})
                            body = text if reading_result or result.get("purpose") == "chat_media" else "【系统】" + text
                            delivered = await runtime.send(message.sender, target, Outgoing(body),
                                                           operation, recheck=allowed)
                        if delivered:
                            self._remember_bili_page(message, principal, task_id, status)
                            if result.get("status") in {"candidates", "empty_page"}:
                                page = result.get("page", 1)
                                title = f"B 站搜索第 {page} 页" if type(page) is int and 1 <= page <= 3 else "B 站搜索"
                                detail = "候选，未阅读" if result["status"] == "candidates" else "没有候选"
                                self._record_command((principal, target.storage_key), ("/bili", "search"),
                                                     f"{title}结果已送达（{detail}）。")
                        # False means the transport already holds the same operation key.
                        await asyncio.to_thread(store.finish_discovery_reply, task_id)
                        return
                    await asyncio.sleep(1)
        except (LookupError, OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            logger.info("FFA Bilibili discovery result delivery unconfirmed (%s)", type(exc).__name__)
            try:
                if await asyncio.to_thread(runtime.outbound_state, target, operation) is not None:
                    await asyncio.to_thread(store.finish_discovery_reply, task_id)
            except (OSError, RuntimeError, sqlite3.Error) as settle_error:
                logger.info("FFA Bilibili discovery reply remains pending (%s)", type(settle_error).__name__)

    async def _deliver_bili_screenshot(self, runtime, tasks, message, principal, task_id, operation, result, allowed):
        from tempfile import TemporaryDirectory

        from fat_fish.communication.model import Media, Outgoing
        from fat_fish.external_platform.bili_media import validate_screenshot

        target = message.conversation
        slot = runtime.connections.get(target.provider)
        image = await asyncio.to_thread(tasks.store.discovery_screenshot, task_id, tasks.namespace(message, principal))
        if image is not None:
            try:
                await asyncio.to_thread(validate_screenshot, image)
            except (OSError, ValueError):
                image = None
        if slot is None or not slot.enabled or Capability.IMAGE not in getattr(slot.provider, "capabilities", ()):
            reply = Outgoing("【系统】原会话目前无法接收截图附件。")
        elif image is None:
            reply = Outgoing("【系统】截图已过期或无法核验，请重新指定时间点。")
        else:
            with TemporaryDirectory(prefix="feiyu-video-frame-", dir=self.path.parent) as directory:
                path = Path(directory) / "视频截图.jpg"
                await asyncio.to_thread(path.write_bytes, image)
                seconds = result["seconds"]
                if type(seconds) not in {float, int}:
                    raise ValueError("Screenshot time missing from delivered result")
                reply = Outgoing(f"视频第 {seconds:g} 秒附近的画面。",
                                 (Media("image", str(path), "image/jpeg", path.name),))
                return await runtime.send(message.sender, target, reply, operation, recheck=allowed)
        return await runtime.send(message.sender, target, reply, operation, recheck=allowed)

    async def _deliver_bili_dm_read(self, runtime, message, principal, origin, status, allowed):
        service = self._external_dm
        if service is None or service.task_reply is None:
            return False
        revision = await asyncio.to_thread(self._bili_read_dm_revision, message, principal)
        if revision is None or origin != f"dm:{revision}":
            return True
        ingress = await asyncio.to_thread(runtime.seen.delivery, "ingress", message.event_id)
        if ingress == "processing":
            return None  # The short acknowledgement is still using this conversation.
        if ingress not in {"completed", "unknown", "uncertain"}:
            return False
        room = message.conversation
        reply_key = (f"reply:{room.storage_key}", f"{message.event_id}:bili-read")
        terminal = {"submitted", "unknown", "uncertain"}
        if await asyncio.to_thread(runtime.seen.delivery, *reply_key) in terminal:
            return True
        result = status.get("result") or {}
        summary = result.get("summary") or {}
        source = (result.get("source") or {}).get("url")
        from fat_fish.integrations.bilibili_read import BILI_READ_FAILURES, resolve

        ref = resolve(source) if isinstance(source, str) else None
        raw = summary.get("text") if summary.get("status") == "generated" else result.get("text")
        text = re.sub(r"^内容概括[：:]\s*", "", bili_plain_text(raw.splitlines()[0])) if isinstance(raw, str) and raw else ""
        if result.get("purpose") == "chat_media":
            from fat_fish.integrations.web_search import format_bili_chat_media

            body = format_bili_chat_media(result, max_chars=280)
        elif text and ref and not contains_secret(text):
            suffix = f"\n{ref.url}"
            budget = 600 - len(suffix.encode("utf-16-le"))
            text = text[:150].encode("utf-16-le")[:budget].decode("utf-16-le", errors="ignore")
            body = text + suffix
        elif ref and result.get("status") in {"partial", "complete"}:
            body = f"这次没读到足够的信息来讲清楚它。\n{ref.url}"
        else:
            body = "这次没读到这条内容。"
            failure_code = result.get("failure_code")
            if isinstance(failure_code, str) and failure_code in BILI_READ_FAILURES:
                body += "\n" + BILI_READ_FAILURES[failure_code]

        def same_revision():
            return self._bili_read_dm_revision(message, principal) == revision

        with runtime.identities.verified_native_scope(message.sender, room, same_revision):
            admission = await asyncio.to_thread(runtime.authorize, message)
            if admission is None or admission.principal_id != principal or admission.role != Role.OWNER:
                return True
            try:
                result = await service.task_reply(runtime, message, admission, body,
                                                  lambda: same_revision() and allowed())
            except NotSubmitted:
                return False  # The trusted transport rejected the reply before dispatch.
            except OSError:
                logger.info("FFA Bilibili task reply was not independently confirmed")
                return True  # A transport error may follow external dispatch.
        return result is not None or await asyncio.to_thread(runtime.seen.delivery, *reply_key) in terminal

    async def _bili_command(self, runtime, message, admission, words, event):
        args = tuple(words[1:])
        if args == ("help",) or len(args) == 2 and args[1] == "help":
            return bili_help(message.conversation.kind is ChatKind.PRIVATE, admission.role == Role.OWNER,
                             args[0] if len(args) == 2 else None)
        if os.getenv("FFA_BILI_RUNTIME_DISABLED") == "1":
            return _settings_reply(event, "Bilibili 未启动。可在 DeepSeek Harness 的「聊天」设置启动。",
                                   code="platform_offline")

        from fat_fish.external_platform.interaction_settings import InteractionSettings
        from fat_fish.external_platform.policy import Admission as ExternalAdmission

        if isinstance(event, _ManagementEvent) or message.conversation.kind is not ChatKind.PRIVATE:
            return _settings_reply(event, "请在已认证的私聊中输入 /bili 指令。", code="not_authorized")
        if args[:1] == ("share",) and len(args) > 1 and args != ("share", "reconcile"):
            try:
                args = (*args[:-1], delivery_channel(args[-1]))
            except ValueError:
                return "B 站分享渠道无效。"
        if args == ("share", "reconcile"):
            return await self._bili_share(runtime, message, admission, None, "bilibili_dm", reconcile=True)
        if len(args) == 2 and args[0] == "share":
            return await self._bili_share(runtime, message, admission, None, args[1])
        if len(args) >= 3 and args[:2] == ("share", "reconcile"):
            if len(args) not in {3, 4} or args[-1] not in {"bilibili_dm", "bilibili_mention"}:
                return "使用 /bili share reconcile bili_dm 或 /bili share reconcile bili_mention。"
            token = args[2] if len(args) == 4 else None
            return await self._bili_share(runtime, message, admission, token, args[-1], reconcile=True)
        if len(args) == 3 and args[0] == "share":
            return await self._bili_share(runtime, message, admission, args[1], args[2])
        if args == ("recommend",):
            return await self._bili_recommend(runtime, message, admission, event)
        if args[:1] == ("recommend",):
            if admission.role != Role.OWNER:
                return "只有主人可以使用 B 站推荐。"
            tasks = self._start_external_reads()
            try:
                options = expand_schedule("recommend", args[1:], tasks.store.clock())
                plan = await asyncio.to_thread(tasks.recommendations.configure, message, admission.principal_id,
                                               options)
            except (PermissionError, ValueError, KeyError, OverflowError):
                return _settings_reply(event, "推荐设置未保存。\n" + bili_help(True, True, "recommend"))
            if not plan:
                return _settings_reply(event, "主动推荐已关闭。", applied=options == ("off",))
            config = plan["config"]
            if config["expires"] <= tasks.store.clock():
                return "主动推荐授权已过期。"
            expires = format_expiry(config["expires"], ZoneInfo(config["timezone"]))
            tasks.scheduler.notify()
            slot = f"每日 {config['at']}" if config.get("at") else f"{config['starts']}–{config['stops']}"
            channel = {"here": "当前私聊", "qq": "QQ", "lark": "飞书", "bilibili_dm": "B 站私信",
                       "bilibili_mention": "B 站评论 @"}.get(config.get("channel", "here"), "不可用")
            status = (f"主动推荐：{config['timezone']} {slot}，渠道 {channel}，到期 {expires}，"
                      f"每天最多 {config.get('quota', 1)} 条。")
            if args[1:] == ("status",):
                last = await asyncio.to_thread(tasks.store.latest_recommendation_outcome,
                                               tasks.namespace(message, admission.principal_id), plan["revision"])
                if last:
                    result = last["result"]
                    outcome = ("已送达。" if result.get("status") == "submitted" else result.get("reason"))
                    if isinstance(outcome, str) and not contains_secret(outcome):
                        status += "\n最近一次：" + outcome[:180]
            return _settings_reply(event, status, applied=options[:1] in {("on",), ("at",)})
        if args[:2] == ("interest", "mine"):
            actor = await self._refresh_share_actor(runtime, message, admission.principal_id)
            if not actor.may_recommend:
                return "只有主人可以管理 B 站推荐兴趣。"
            return await asyncio.to_thread(self._bili_interest_command, runtime, message,
                                           admission.principal_id, args[1:])
        if admission.role != Role.OWNER:
            return "请由主人在已认证的私聊中输入 /bili 指令。"
        if args[:1] == ("feedback",):
            if len(args) < 3 or message.media:
                return "用法：/bili feedback <B 站链接> <对此内容的评价>。请在私聊中发送纯文本。"
            principal = admission.principal_id

            def feedback_allowed():
                current = runtime.authorize(message)
                return current is not None and current.role == Role.OWNER and current.principal_id == principal

            text = message.text.split(maxsplit=3)[-1].strip()
            result = await self.memory_bridge.record_content_feedback(message, principal, args[1], text, feedback_allowed)
            return {
                "accepted": "已提交到你的私域记忆，来源绑定此 B 站内容。",
                "duplicate": "这条评价已经提交。",
                "invalid": "请提供有效的 B 站链接和简短评价，避免写入敏感信息。",
                "busy": "记忆后台暂忙，稍后可重新提交。",
            }.get(result, "当前私聊未授权或未启用记忆写入。")
        if args[:1] == ("interest",):
            return await asyncio.to_thread(self._bili_interest_command, runtime, message,
                                           admission.principal_id, args[1:])
        if args[:1] == ("access",) and len(args) in {2, 3}:
            return await self._bili_access_command(runtime, message, admission.principal_id, args[1:])
        if args[:1] in {("favorite",), ("like",), ("like-dynamic",)}:
            return await self._bili_video_interaction_command(runtime, message, admission, args[0], args[1:])
        if args[:1] == ("comment",):
            return await self._bili_comment_command(runtime, message, admission, args[1:], event)
        if args[:1] == ("publish",):
            return await self._bili_publication_command(runtime, message, admission, args[1:], event)
        if args[:1] == ("revise",):
            return await self._bili_dynamic_revision_command(runtime, message, admission, args[1:], event)
        if args == ("policy", "reconcile"):
            from fat_fish.external_platform.publication import PublicationStore

            current = runtime.authorize(message)
            principal = admission.principal_id
            if current is None or current.role != Role.OWNER or current.principal_id != principal:
                return "只有主人可以核验自主日总结。"
            bot = os.getenv("FFA_BILI_BOT_UID")
            ledger = await asyncio.to_thread(PublicationStore, self.path.with_name("ffa-external-operations.db"))
            pending = await asyncio.to_thread(ledger.unresolved_daily, principal, bot) if bot else None
            if not pending:
                if bot and await asyncio.to_thread(ledger.daily_frozen_on_other_account, principal, bot):
                    return "先前的肥鱼助手账号有日总结待核对，请用原账号核验后再继续发布。"
                return "目前没有需要核对发布结果的日总结。"
            if not pending["receipt"]:
                return "这条日总结缺少平台回执，继续保留待核对。"
            return await self._bili_publication_command(
                runtime, message, admission, ("reconcile", pending["id"], str(pending["version"]), pending["digest"]), event)
        if args[:1] == ("policy",):
            result = await asyncio.to_thread(self._bili_daily_policy, runtime, message, admission.principal_id, args[1:],
                                             result_event=event)
            if args[1:2] in {("on",), ("at",)} and getattr(self, "context", None) is not None:
                self._start_external_reads().scheduler.notify()
            return result
        if args[:1] == ("reply-watch",):
            return "自动回复已改为按作者管理，不再设置链接或时段。请打开 DeepSeek Harness 的「Bilibili → 互动」。"
        if args[:1] == ("reply-policy",):
            if admission.role != Role.OWNER:
                return "只有主人可以管理 B 站自动回复策略。"
            settings = InteractionSettings(self.path.with_name("ffa-external-policy.db"))
            if len(args) >= 3 and args[1] == "save":
                try:
                    await asyncio.to_thread(self._save_bili_reply_policy, settings, args[2:],
                                            authorize=lambda: bool((live := runtime.authorize(message))
                                            and live.principal_id == admission.principal_id and live.role == Role.OWNER))
                except (ValueError, PermissionError):
                    return "设置未保存。请检查回复额度及作者 UID。"
                return "B 站自动回复策略已保存。"
            reply = await asyncio.to_thread(settings.replies)
            return (f"陌生用户每七天最多 {reply['stranger_replies_per_7d']} 条，"
                    f"肥鱼助手用户最多 {reply['assistant_user_replies_per_7d']} 条。受限作者 " + ("、".join(reply["authors"]) or "无") + "。")
        if args[:1] == ("daily-recommendation",):
            tasks = self._start_external_reads()
            options = args[1:]
            try:
                options = expand_schedule("daily-recommendation", options, tasks.store.clock())
                enabled = await asyncio.to_thread(tasks.configure_daily_recommendation, message, admission.principal_id,
                                                  options)
            except (ValueError, PermissionError, ZoneInfoNotFoundError) as error:
                if options[:1] == ("on",):
                    reason = {
                        "Allow at least five minutes per exploration": "每轮探索至少要留五分钟，请把时段拉长一点。",
                        "No public exploration topics": "请先在「聊天」设置里加一条可以用于 B 站搜索的兴趣。",
                    }.get(str(error), "请检查兴趣、探索时段、授权期限和送达方式。")
                    return _settings_reply(event, "每日推荐还没开启。" + reason,
                                           code="invalid_recommendation_policy")
                return "每日推荐设置未能处理。"
            if options:
                tasks.scheduler.notify()
            return _settings_reply(event, "每日推荐已开启。读完符合条件的视频后，会按所选渠道尝试送达。"
                                   if enabled else "每日推荐已关闭。", applied=bool(options))
        if args[:1] == ("schedule",):
            tasks = self._start_external_reads()
            owner_exploration = args[1:2] == ("owner",)
            options = args[2:] if owner_exploration else args[1:]
            label = "主人兴趣探索" if owner_exploration else "肥鱼助手自主探索"
            if options[:1] == ("on",) and not tasks.exploration_configured:
                return _settings_reply(event, "DeepSeek Harness 的阅读功能尚未就绪，暂时无法开启探索。",
                                       code="reading_not_ready")
            try:
                options = expand_schedule("schedule", options, tasks.store.clock())
                kwargs = {"kind": "owner"} if owner_exploration else {}
                plan = await asyncio.to_thread(tasks.configure_schedule, message, admission.principal_id, options,
                                               **kwargs)
            except (ValueError, PermissionError, ZoneInfoNotFoundError, OverflowError):
                return _settings_reply(event, "探索计划未保存。\n" + bili_help(True, True, "schedule"))
            if options[:1] in {("on",), ("off",)}:
                tasks.scheduler.notify()
            if not plan or not plan["enabled"]:
                return _settings_reply(event, f"{label}已关闭。", applied=options == ("off",))
            if not tasks.exploration_configured:
                return "探索计划已保存。DeepSeek Harness 的阅读功能就绪后才能开始探索。"
            config = plan["config"]
            return _settings_reply(event, f"{label}每日 {config['starts']}–{config['stops']} "
                                   f"（{config['timezone']}，{format_expiry(config['expires'], ZoneInfo(config['timezone']))}）。"
                                   f"每天最多探索 {config['quota']} 次，每次最多探索 {config['videos_per_run']} 个不同视频。"
                                   + ("今天已有探索安排。" if plan["latest"] else ""), applied=options[:1] == ("on",))
        if args[:1] == ("explore",) and (len(args) <= 2 or len(args) == 3 and args[1] == "push"):
            from fat_fish.tasks.owner_reads import ExplorationAlreadyRead

            tasks = self._start_external_reads()
            origin = (self._capture_discovery_origin(runtime, message)
                      if message.conversation.provider.platform in {"qq", "lark"} else None)
            deliver = args[1:2] == ("push",)
            targets = args[2:] if deliver else args[1:]
            try:
                target = targets[0] if targets else None
                task = await asyncio.to_thread(tasks.submit_exploration, message, admission.principal_id, target,
                                               discovery_origin=origin, deliver_on_complete=deliver)
            except ExplorationAlreadyRead:
                return "这条内容已经读过，或正在探索。要回顾的话，可以直接问我。"
            except ValueError:
                if deliver:
                    return "探索并推荐需要先启用你的推荐兴趣和 DeepSeek Harness。"
                return "探索需要先启用肥鱼助手的自主兴趣和 DeepSeek Harness。可附一个公开的 B 站视频或动态链接。"
            auto = self._notify_bili_discovery(tasks, runtime, message, admission.principal_id, task,
                                              auto=origin is not None)
            result = ("已安排探索，完成后会在这里告诉你。"
                      if auto else "已安排探索，可发送 /bili status 查看进度。")
            if deliver:
                result += "确认视频符合兴趣且尚未推荐过，就会按已开启的设置尝试送达。"
            return result
        if len(args) >= 2 and args[0] == "search":
            tasks = self._start_external_reads()
            origin = self._capture_discovery_origin(runtime, message)
            try:
                task = await asyncio.to_thread(tasks.submit_search, message, admission.principal_id, " ".join(args[1:]),
                                               discovery_origin=origin)
            except ValueError:
                return "请提供不含链接或敏感内容的公开搜索关键词。"
            auto = self._notify_bili_discovery(tasks, runtime, message, admission.principal_id, task,
                                              auto=origin is not None)
            return None if auto else "已安排 B 站搜索。可用 /bili results 查看结果。"
        if args in {("results",), ("results", "next"), ("results", "cancel")}:
            tasks = self._start_external_reads()
            if args[-1] == "next":
                origin = self._capture_discovery_origin(runtime, message)
                expected = event.get_extra("_ffa_bili_expected_page") if hasattr(event, "get_extra") else None
                retry = expected is not None and event.get_extra("_ffa_bili_retry_search")
                submit = tasks.submit_search_retry if retry else tasks.submit_next_search
                try:
                    task = await asyncio.to_thread(submit, message, admission.principal_id,
                                                   expected_task=expected, discovery_origin=origin)
                except ValueError:
                    if retry:
                        return "这次搜索已变化，请重新发送要搜的关键词。"
                    return "没有可继续的搜索页。可先用 /bili results 查看最近一次搜索。"
                auto = self._notify_bili_discovery(tasks, runtime, message, admission.principal_id, task,
                                                  auto=origin is not None)
                if auto:
                    return None
                return "已重新搜索。可用 /bili results 查看。" if retry else "正在查找下一页。可用 /bili results 查看。"
            cancelling = args[-1] == "cancel"
            snapshot = await asyncio.to_thread(tasks.latest_discovery, message, admission.principal_id,
                                               require_web=not cancelling)
            if snapshot is None:
                return "当前私聊没有可查看的 B 站搜索结果。"
            if cancelling:
                accepted = await asyncio.to_thread(tasks.cancel, message, admission.principal_id, snapshot["id"])
                return "已开始取消最近的查询。" if accepted else "最近的候选查询已结束。"
            event.set_extra("_ffa_bili_replayed_page", snapshot)
            return self._format_bili_discovery(snapshot)
        if len(args) == 2 and args[0] == "favorite-status":
            tasks = self._start_external_reads()
            try:
                task = await asyncio.to_thread(tasks.submit_favorite_state, message, admission.principal_id, args[1])
            except ValueError:
                return "请先设置肥鱼助手的私有收藏夹，再提供本私聊的视频阅读编号。"
            tasks.scheduler.notify()
            return f"收藏状态核验已入队：{task}。使用 /bili status {task} 查看。"
        if len(args) == 2 and args[0] in {"reply-candidates", "reply-auto"}:
            tasks = self._start_external_reads()
            autonomous = args[0] == "reply-auto"
            try:
                task = await asyncio.to_thread(tasks.submit_reply_candidates, message, admission.principal_id,
                                               args[1], autonomous=autonomous)
            except ValueError:
                return ("请先开启 B 站互动，并确认已成功读取要回复的内容。"
                        if autonomous else "请提供本私聊的 B 站视频或动态阅读编号。")
            tasks.scheduler.notify()
            action = "自主回复任务" if autonomous else "回复候选检查"
            return f"{action}已入队：{task}。使用 /bili status {task} 查看。"
        if len(args) == 2 and args[0] == "related":
            tasks = self._start_external_reads()
            origin = self._capture_discovery_origin(runtime, message)
            try:
                task = await asyncio.to_thread(tasks.submit_related_videos, message, admission.principal_id, args[1],
                                               discovery_origin=origin)
            except ValueError:
                return "请提供明确的 B 站 BV 视频链接。"
            auto = self._notify_bili_discovery(tasks, runtime, message, admission.principal_id, task,
                                              auto=origin is not None)
            return None if auto else "正在查找相关视频。可用 /bili results 查看。"
        if len(args) == 2 and args[0] == "creator":
            tasks = self._start_external_reads()
            origin = self._capture_discovery_origin(runtime, message)
            try:
                if args[1] == "next":
                    task = await asyncio.to_thread(tasks.submit_next_creator_activity, message,
                                                   admission.principal_id, discovery_origin=origin)
                else:
                    task = await asyncio.to_thread(tasks.submit_creator_activity, message, admission.principal_id,
                                                   args[1], discovery_origin=origin)
            except ValueError:
                if args[1] == "next":
                    return "当前私聊的最新查询没有可继续读取的创作者活动。"
                return "请提供 B 站创作者 UID、主页、视频或动态链接，或当前私聊已核验的读取任务。"
            auto = self._notify_bili_discovery(tasks, runtime, message, admission.principal_id, task,
                                              auto=origin is not None)
            return None if auto else "正在读取创作者的公开活动。可用 /bili results 查看。"
        if args[:1] == ("vision",):
            if (len(args) not in {3, 4} or args[2] != "allow-upload"
                    or len(args) == 4 and args[3] not in {"subtitle-strip", "storyboard"} or message.media):
                return "用法：/bili vision <已读视频任务 ID> allow-upload [subtitle-strip|storyboard]。视觉模型只收到本次选择的公开画面样本。"
            tasks = self._start_external_reads()
            try:
                task = await asyncio.to_thread(tasks.submit_video_vision, message, admission.principal_id, args[1],
                                               **({"view": args[3]} if len(args) == 4 else {}))
            except ValueError:
                return "需要启用外部视觉分析、隔离媒体工具并提供已核验的短单分 P 视频任务 ID。"
            tasks.scheduler.notify()
            return f"公开画面分析已入队：{task}。使用 /bili status {task} 查看。"
        if args[:1] == ("transcribe",):
            if len(args) != 3 or args[2] != "allow-upload" or message.media:
                return "用法：/bili transcribe <已读视频任务 ID> allow-upload。该命令允许将公开视频开头最多 12 秒语音发送给 DeepSeek ASR。"
            tasks = self._start_external_reads()
            try:
                task = await asyncio.to_thread(tasks.submit_audio_transcription, message, admission.principal_id, args[1])
            except ValueError:
                return "需要启用外部语音转写、隔离媒体工具并提供已核验的短单分 P 视频任务 ID。"
            tasks.scheduler.notify()
            return f"公开语音转写已入队：{task}。使用 /bili status {task} 查看。"
        if len(args) == 2 and args[0] in {"frames", "media"}:
            tasks = self._start_external_reads()
            try:
                task = await asyncio.to_thread(tasks.submit_frames, message, admission.principal_id, args[1],
                                               include_audio=args[0] == "media")
            except ValueError:
                return "需要启用隔离媒体工具，并提供当前私聊已完成的单分 P、90 秒内的视频任务 ID。"
            tasks.scheduler.notify()
            return f"媒体采样已入队：{task}。使用 /bili status {task} 查看覆盖范围。"
        if args[:1] == ("subtitles",):
            usage = ("用法：/bili subtitles <当前私聊已完成的视频任务 ID> [分 P] [list|语言] "
                     "[起始秒 结束秒]。时间窗须在该分 P 内，最长 300 秒。")
            if len(args) not in {2, 3, 4, 6}:
                return usage
            tasks = self._start_external_reads()
            try:
                window = {"start_seconds": int(args[4]), "end_seconds": int(args[5])} if len(args) == 6 else {}
                part, language = 1, "auto"
                if len(args) >= 4:
                    part, language = int(args[2]), args[3]
                elif len(args) == 3:
                    if args[2].isascii() and args[2].isdecimal():
                        part = int(args[2])
                    else:
                        language = args[2]
                task = await asyncio.to_thread(tasks.submit_subtitles, message, admission.principal_id,
                                               args[1], part=part, language=language, **window)
            except ValueError:
                return usage
            tasks.scheduler.notify()
            return f"字幕读取已入队：{task}。使用 /bili status {task} 查看。"
        if len(args) in {3, 4} and args[0] == "thread":
            tasks = self._start_external_reads()
            try:
                task = await asyncio.to_thread(tasks.submit_thread, message, admission.principal_id,
                                               args[1], root=args[2], page=int(args[3]) if len(args) == 4 else 1)
            except ValueError:
                return "请提供当前私聊已完成的评论样本任务 ID、样本中的根评论 ID 和页码 1–3。"
            tasks.scheduler.notify()
            return f"楼中楼已入队：{task}。使用 /bili status {task} 查看。"
        if len(args) in {2, 3, 4} and args[0] == "comments":
            tasks = self._start_external_reads()
            try:
                if len(args) == 3 and args[2] in {"hot", "time"}:
                    page, sort = 1, args[2]
                else:
                    page = int(args[2]) if len(args) >= 3 else 1
                    sort = args[3] if len(args) == 4 else "hot"
                task = await asyncio.to_thread(tasks.submit_comments, message, admission.principal_id,
                                               args[1], page=page, sort=sort)
            except ValueError:
                return "请提供当前私聊已完成的视频任务 ID、页码 1–3 和可选排序 hot 或 time。"
            tasks.scheduler.notify()
            return f"评论页已入队：{task}。使用 /bili status {task} 查看。"
        if args == ("status",) or (len(args) == 2 and args[0] in {"read", "status", "cancel"}):
            tasks = self._start_external_reads()
            if args[0] == "read":
                from fat_fish.integrations.bili_shortlink import expand_bilibili_shortlink
                from fat_fish.integrations.bilibili_read import resolve

                def may_read():
                    return tasks.authorized(message, admission.principal_id)

                if not await asyncio.to_thread(may_read):
                    return "当前私聊未获准读取 B 站链接。"
                reference = resolve(args[1])
                if reference is None:
                    try:
                        reference = await expand_bilibili_shortlink(args[1], may_read)
                    except PermissionError:
                        return "联网权限已变化，本次未提交读取任务。"
                if reference is None:
                    return "链接未能解析，请发送完整的 B 站视频、动态或专栏链接。"
                try:
                    task = await asyncio.to_thread(tasks.submit, message, admission.principal_id, reference.url)
                except PermissionError:
                    return "当前私聊的外部读取或 B 站私信授权已变化。"
                is_dm = message.conversation.provider.platform == "bilibili"
                self._notify_bili_discovery(tasks, runtime, message, admission.principal_id, task, auto=is_dm)
                if is_dm:
                    return "已安排 B 站阅读，完成后会回复到这个私聊。"
                return f"读取已入队：{task}。使用 /bili status {task} 查看。"
            if args[0] == "cancel":
                accepted = await asyncio.to_thread(tasks.cancel, message, admission.principal_id, args[1])
                return ("正在停止这次读取。"
                        if accepted else "当前会话没有可取消的该任务。")
            status = await asyncio.to_thread(tasks.status, message, admission.principal_id,
                                           args[1] if len(args) == 2 else None)
            if status is None:
                return "当前私聊没有可查看的探索记录。" if len(args) == 1 else "当前会话没有可见的该任务。"
            return self._format_bili_task_status(status)

        if args not in {(), ("interact",), *(("interact", mode) for mode in ("on", "off", "restricted", "full"))}:
            return (
                "请发送 B 站链接，直接告诉我你想看什么。\n"
                "常用命令：/bili search <关键词>、/bili explore、/bili status。\n"
                "完整指令见 /bili help。\n"
                "探索和互动方式可在 DeepSeek Harness 的「Bilibili」设置中调整。"
            )
        mode = ("restricted" if args[-1] == "on" else args[-1]) if len(args) == 2 else None

        def apply():
            current = runtime.authorize(message)
            if current is None or current.role != Role.OWNER or current.principal_id != admission.principal_id:
                raise PermissionError("Owner admission changed")
            settings = InteractionSettings(self.path.with_name("ffa-external-policy.db"))
            return settings.apply(ExternalAdmission(authenticated=True, owner=True), mode, source={
                "room": message.conversation.storage_key, "sender": message.sender.subject,
                "principal": admission.principal_id, "since": int(time.time()),
            } if mode else None)

        policy = await asyncio.to_thread(apply)
        state = {"full": "完全模式", "restricted": "受限模式", "off": "禁用模式"}[policy.mode]
        return f"B 站自主互动授权：{state}。"



    def _share_bili_account(self, runtime, principal, bot):
        matches = []
        for address, slot in runtime.connections.copy().items():
            if address.platform == "bilibili" and slot.enabled and slot.provider.bot == bot:
                matches.extend(runtime.identities.accounts_for(principal, address))
        return matches[0] if len(matches) == 1 else None

    def _share_actor(self, runtime, message, principal):
        from fat_fish.external_platform.policy import Admission as ExternalAdmission

        current = runtime.authorize(message)
        owner = bool(current and current.principal_id == principal and current.role == Role.OWNER)
        return ExternalAdmission(authenticated=owner, owner=owner)

    async def _refresh_share_actor(self, runtime, message, principal):
        return await asyncio.to_thread(self._share_actor, runtime, message, principal)

    async def _dispatch_scheduled_bili_share(self, runtime, message, recipient, token, channel, *, authorize):
        admission = await asyncio.to_thread(runtime.authorize, message)
        if admission is None or admission.principal_id != recipient or not await asyncio.to_thread(authorize):
            return "not_submitted"
        result = await self._bili_share(runtime, message, admission, token, channel,
                                        scheduled=True, extra_authorize=authorize)
        if result in {"submitted", "unknown", "not_submitted"}:
            return result
        reason = result if isinstance(result, str) and not contains_secret(result) else "所选 B 站渠道不可用。"
        return "not_submitted", reason

    async def _bili_share(self, runtime, message, admission, token, selected, *, reconcile=False,
                          scheduled=False, extra_authorize=None):
        from fat_fish.external_platform.bili_access import BiliAccessStore
        from fat_fish.external_platform.bili_dm_reply import WhalePrivatePublisher
        from fat_fish.external_platform.bili_poller import WhalePrivateReader
        from fat_fish.external_platform.policy import Channel, Role as ExternalRole
        from fat_fish.external_platform.share import ShareDispatch, scheduled_mention_description
        from fat_fish.integrations.bilibili_read import resolve
        from fat_fish.memory.runtime import Evidence
        from fat_fish.tasks.store import ShareQuotaExceeded, TaskStore

        try:
            channel = Channel(selected)
        except ValueError:
            return "请选择 qq、lark、bili_dm 或 bili_mention。"
        principal = admission.principal_id
        actor = await self._refresh_share_actor(runtime, message, principal)
        if actor.role is ExternalRole.VISITOR:
            return "只有主人可以发送 B 站推荐。"
        if token is not None and not re.fullmatch(r"[0-9a-f]{32}", token):
            return "请提供当前推送回执中的有效编号。"
        path = self.path.with_name("ffa-external-reads.db")
        if not path.exists():
            return "当前没有可用的推送回执。"
        store = await asyncio.to_thread(TaskStore, path)
        if token is None:
            token = await asyncio.to_thread(store.latest_share_token, principal,
                                            pending_channel=channel.value if reconcile else None)
            if token is None:
                return ("当前身份在该渠道没有仍可核验的 B 站分享。" if reconcile
                        else "没有发给当前身份的有效推送回执。")
        scheduled_channel = {"scheduled_channel": channel.value} if scheduled else {}

        def current_offer():
            return store.share_offer(token, principal, **scheduled_channel)

        offer = await asyncio.to_thread(current_offer)
        if offer is None and reconcile and channel in {Channel.BILIBILI_DM, Channel.BILIBILI_MENTION}:
            scheduled_channel["scheduled_channel"] = channel.value
            offer = await asyncio.to_thread(current_offer)
        if offer is None:
            return "没有发给当前身份的有效推送回执。"
        ref = resolve(offer["target"])
        bot = os.getenv("FFA_BILI_BOT_UID")
        origin = offer["evidence"]
        if not ref or ref.url != offer["target"] or not bot or origin.get("bot") != bot:
            return "该推送缺少仍然有效的公开来源。"
        fresh_video = origin.get("fresh_video") is True
        retired_card = origin.get("retired_card") is True
        retired_card_reconcile = (retired_card and reconcile and not scheduled
                                  and channel in {Channel.BILIBILI_DM, Channel.BILIBILI_MENTION})
        if retired_card and not retired_card_reconcile:
            return "当前推送授权已撤销、来源失效或已过期。"
        if fresh_video:
            if (ref.kind != "video" or not ref.native_id.startswith("BV") or not scheduled_channel
                    or channel not in {Channel.BILIBILI_DM, Channel.BILIBILI_MENTION}
                    or not (reconcile or (scheduled and callable(extra_authorize)))):
                return "该推送仅用于既定的自动送达或只读核验。"
        elif not retired_card_reconcile:
            memory = self.memory_bridge.runtime
            if memory is None:
                return "该推送缺少仍然有效的公开来源。"
            scope = self.memory_bridge.public_scope(self.memory_bridge.bot_experience_subject(bot))
            try:
                evidence = Evidence(origin["memory_id"], "", origin["event_id"], "content_read", None, True,
                                    scope.namespace, origin["revision"], source_ref=ref.url,
                                    card_id=origin["card_id"], card_version=origin["card_version"])
            except (KeyError, TypeError):
                return "该推送缺少有效卡片来源。"

        def authorize():
            return (os.getenv("FFA_BILI_BOT_UID") == bot
                    and self._share_actor(runtime, message, principal).role is not ExternalRole.VISITOR
                    and current_offer() == offer and (extra_authorize is None or extra_authorize())
                    and (fresh_video or retired_card_reconcile or memory.evidence_active_now((evidence,))))

        if not await asyncio.to_thread(authorize):
            return "当前推送授权已撤销、来源失效或已过期。"
        dispatcher = ShareDispatch(runtime, store)
        if channel in {Channel.QQ, Channel.LARK}:
            try:
                result = await dispatcher.messaging(token, principal, actor, channel, offer, message.conversation,
                                                    authorize=authorize)
            except NotSubmitted:
                return "所选 QQ 或飞书会话暂不可达。"
            except PermissionError:
                return "所选平台没有唯一、已验证且获准的接收者私聊。"
            except OSError:
                return "所选会话在线状态或平台权限暂时无法核验。"
        elif channel is Channel.BILIBILI_DM:
            if os.getenv("FFA_BILI_ENABLE_PRIVATE_CHAT") != "1":
                return "此实例尚未启用 B 站私信能力。"
            account = await asyncio.to_thread(self._share_bili_account, runtime, principal, bot)
            if account is None:
                return "当前推送接收者没有唯一的已绑定 B 站账号。"
            cli = Path(os.getenv("FFA_BILI_WHALE_CLI") or "")
            profile = os.getenv("FFA_BILI_WHALE_PROFILE_DIR") or ""
            if not cli.is_absolute() or cli.name != "bili.mjs" or not cli.is_file():
                return "B 站连接尚未就绪，请检查肥鱼助手的 Bilibili 设置。"
            access = await asyncio.to_thread(BiliAccessStore, self.path.with_name("ffa-external-policy.db"), bot)
            try:
                reader = WhalePrivateReader(tools=cli.parent, profile=profile, bot=bot)
                if not await asyncio.to_thread(access.dm_revision, account.subject):
                    return "接收者的 B 站私信会话未获授权。"
                observed = await reader.refresh_relationship(access, peer=account.subject)
            except (OSError, ValueError):
                return "无法核实接收者的 B 站私信可达性。"

            def can_dm():
                current = self._share_bili_account(runtime, principal, bot)
                state = access.resolve(account.subject, authenticated=True, owner=actor.owner, reachable=observed)
                return (authorize() and current == account and state["verified_mutual"] and state["may_contact"]
                        and os.getenv("FFA_BILI_ENABLE_PRIVATE_CHAT") == "1")

            if not await asyncio.to_thread(can_dm):
                return "接收者的互关、会话授权或账号绑定未通过复核。"
            try:
                if reconcile:
                    result = await dispatcher.reconcile_bilibili_dm(token, offer, account.subject,
                                                                    authorize=can_dm, reader=reader,
                                                                    **({"scheduled": True} if scheduled_channel else {}))
                else:
                    publisher = WhalePrivatePublisher(tools=cli.parent, profile=profile, bot=bot)
                    result = await dispatcher.bilibili_dm(token, principal, actor, offer, account.subject,
                                                          authorize=can_dm, publisher=publisher, reader=reader,
                                                          **({"scheduled": True} if scheduled else {}))
            except PermissionError:
                return "接收者的 B 站私信授权已变化。"
            except ValueError:
                return "B 站私信工具配置不可用。"
            if scheduled:
                return result
            if result == "unknown" and not reconcile:
                return "B 站私信投递结果待核对。可在推送有效期内使用 /bili share reconcile 只读核验。"
        else:
            from fat_fish.external_platform.bili_comment_post import CommentIntent, WhaleCommentPublisher
            from fat_fish.external_platform.interaction_settings import InteractionSettings
            from fat_fish.integrations.bilibili_read import read_target

            if not reconcile and os.getenv("FFA_BILI_ENABLE_COMMENT_PUBLICATION") != "1":
                return "此实例尚未启用公开评论。"
            policy = InteractionSettings(self.path.with_name("ffa-external-policy.db"))
            interaction = None if reconcile else await asyncio.to_thread(policy.apply, actor)
            if interaction is not None and not interaction.enabled:
                return "主人的自主互动总开关目前关闭。"
            account = await asyncio.to_thread(self._share_bili_account, runtime, principal, bot)
            if account is None or account.subject == bot:
                return "当前推送接收者没有唯一可提及的 B 站绑定账号。"
            cli = Path(os.getenv("FFA_BILI_WHALE_CLI") or "")
            if not cli.is_absolute() or cli.name != "bili.mjs" or not cli.is_file():
                return "B 站连接尚未就绪，请检查肥鱼助手的 Bilibili 设置。"

            target_author = None
            comments = self._start_external_reads().autonomous_comments if not reconcile else None

            def can_mention():
                current = self._share_bili_account(runtime, principal, bot)
                return (authorize() and current == account
                        and (reconcile or (policy.apply(actor) == interaction
                                           and comments.target_allowed(target_author)
                                           and os.getenv("FFA_BILI_ENABLE_COMMENT_PUBLICATION") == "1")))

            try:
                publisher = WhaleCommentPublisher(cli.parent, os.getenv("FFA_BILI_WHALE_PROFILE_DIR") or "", bot)
                if reconcile:
                    result = await dispatcher.reconcile_bilibili_mention(
                        token, principal, account.subject, authorize=can_mention, publisher=publisher,
                        **({"scheduled": True} if scheduled_channel else {}))
                    return {"submitted": "公开 @ 分享已独立回读核验。",
                            "unknown": "公开 @ 分享仍待核对，未重新发送。",
                            "already_chosen": "当前回执没有该接收者的待核验公开 @ 分享。"}.get(
                                result, "当前回执没有可核验的公开 @ 分享。")
                name = await publisher.mention_name(account.subject)
                detail = json.loads(await read_target(ref.url, public_only=True))
                target_author = detail.get("metadata", {}).get("author_id")
                if not await asyncio.to_thread(can_mention):
                    return "当前互动模式不允许在该内容下公开 @。"
                metadata = detail.get("metadata") or {}
                coords = ({"oid": metadata.get("aid"), "type": 1} if ref.kind == "video"
                          else metadata.get("comment_target") or {})
                if contains_secret(name) or detail.get("source", {}).get("url") != ref.url:
                    raise ValueError("Unverified public mention target")
                text = scheduled_mention_description(offer) if scheduled else f"分享链接：{ref.url}"
                if not text:
                    return "这条推荐暂时没有可用于公开评论的介绍。"
                intent = CommentIntent(ref.url, coords.get("oid"), coords.get("type"), f"@{name} {text}")
            except (OSError, ValueError):
                return "无法核实实际接收者昵称或内容的评论坐标。"
            try:
                result = await dispatcher.bilibili_mention(token, principal, actor, intent, account.subject,
                                                            authorize=can_mention, publisher=publisher,
                                                            **({"scheduled": True} if scheduled else {}))
            except ShareQuotaExceeded:
                return "近 24 小时的公开分享额度已用完。"
            except PermissionError:
                return "公开分享授权已变化，未提交。"
            if scheduled:
                return result
            if result == "unknown":
                return "公开 @ 分享待核对。可用 /bili share reconcile bili_mention 只读核验。"
        return {
            "submitted": "已通过所选渠道投递给当前推送接收者。",
            "not_submitted": "所选渠道在提交前拒绝了本次投递。",
            "unknown": "所选渠道的投递结果待核对，已保留原渠道和接收者。",
            "already_chosen": "此推送已有分享操作，已保留原渠道和接收者。",
        }[result]

    async def _bili_recommend(self, runtime, message, admission, event):
        from fat_fish.tasks.recommendations import deliver_recommendation

        bot = os.getenv("FFA_BILI_BOT_UID")
        principal = admission.principal_id
        snapshot = lambda: self.chat_settings.external_interest_snapshot(
            self.chat_settings.read(), "user", principal, purpose="recommendation")
        revision, topics = await asyncio.to_thread(snapshot)
        if not (await self._refresh_share_actor(runtime, message, principal)).may_recommend:
            return "只有主人可以请求 B 站推荐。"
        if not bot or not topics:
            return "当前没有已启用的推荐兴趣。"

        def authorize():
            return (self._share_actor(runtime, message, principal).may_recommend
                    and snapshot() == (revision, topics) and os.getenv("FFA_BILI_BOT_UID") == bot)

        async def deliver(receipt, token, allowed, evidence, memory):
            return await self._send_command_receipt(event, None, receipt, management=True, authorized=allowed)

        status = await deliver_recommendation(self._start_external_reads().store, self.memory_bridge, principal,
                                              bot, topics, authorize, deliver)
        if status == "empty":
            return "当前没有符合兴趣且尚未推荐的已读内容。"
        return None if status == "submitted" else "推荐回执未确认。"

    def _bili_interest_command(self, runtime, message, principal, args):
        def authorize():
            if args[0] == "mine":
                return self._share_actor(runtime, message, principal).may_recommend
            current = runtime.authorize(message)
            return current is not None and current.role == Role.OWNER and current.principal_id == principal

        usage = "用法：/bili interest <mine|bot> [on|off|add 主题|remove 主题]"
        if not args or args[0] not in {"mine", "bot"}:
            return usage
        kind = "user" if args[0] == "mine" else "bot"
        subject = principal if kind == "user" else os.getenv("FFA_BILI_BOT_UID")
        if not subject:
            subject = "assistant"
        action = args[1] if len(args) > 1 else "list"
        if (action in {"add", "remove"} and len(args) < 3
                or action not in {"add", "remove"} and len(args) > 2):
            return usage
        try:
            state = self.chat_settings.configure_external_interest(
                kind, subject, action, " ".join(args[2:]), source=message.event_id, authorize=authorize,
            )
        except ValueError:
            return usage
        enabled = "开启" if state["enabled"] else "关闭"
        label = "本人推荐兴趣" if kind == "user" else "肥鱼助手自主兴趣"
        topics = "、".join(state["topics"])[:850] or "暂无"
        return f"{label}（{enabled}）：{topics}。"

    @staticmethod
    def _save_bili_reply_policy(settings, args, *, authorize):
        stranger, *authors = args
        known = int(authors.pop(0).removeprefix("users=")) if authors and authors[0].startswith("users=") else None
        return settings.replies(stranger_limit=int(stranger), assistant_user_limit=known,
                                authors=authors, authorize=authorize)

    async def _bili_access_command(self, runtime, message, principal, args):
        from fat_fish.external_platform.bili_access import BiliAccessStore, resolve_bili_identity
        from fat_fish.external_platform.bili_poller import WhalePrivateReader

        def authorize():
            current = runtime.authorize(message)
            return current is not None and current.role == Role.OWNER and current.principal_id == principal

        if not await asyncio.to_thread(authorize):
            raise PermissionError("Owner admission changed")
        uid = os.getenv("FFA_BILI_BOT_UID")
        if not uid:
            return "肥鱼助手尚未连接 B 站账号。"
        peer, *options = args
        if not re.fullmatch(r"[1-9][0-9]{0,23}", peer) or peer == uid or options not in ([], ["refresh"]):
            return "B 站用户身份自动判定。可用 /bili access <UID> [refresh] 查询。"
        access = await asyncio.to_thread(BiliAccessStore, self.path.with_name("ffa-external-policy.db"), uid)
        if options:
            cli = Path(os.getenv("FFA_BILI_WHALE_CLI") or "")
            if not cli.is_absolute() or cli.name != "bili.mjs" or not cli.is_file():
                return "B 站连接尚未就绪，暂时无法查看关注关系。"
            try:
                reader = WhalePrivateReader(tools=cli.parent, profile=os.getenv("FFA_BILI_WHALE_PROFILE_DIR") or "", bot=uid)
                observed = await reader.refresh_relationship(
                    access, peer=peer, authorize=lambda: authorize() and os.getenv("FFA_BILI_BOT_UID") == uid)
            except (OSError, ValueError):
                observed = False
            if not observed:
                return "暂时无法确认肥鱼助手的 B 站关注关系。"
        identity = await asyncio.to_thread(resolve_bili_identity, runtime, uid, peer, authenticated=True)
        state = await asyncio.to_thread(access.resolve, peer, authenticated=True, identity=identity)
        if state["revoked"]:
            return "该账号当前已被限制。"
        label = {"owner": "主人", "assistant_user": "肥鱼助手用户", "stranger": "陌生用户"}[state["role"]]
        return f"B 站 UID {peer} · {label}。"

    async def _bili_video_interaction_command(self, runtime, message, admission, action, args):
        from hashlib import sha256

        from fat_fish.communication.model import key
        from fat_fish.external_platform.bili_comment_post import CommentIntent
        from fat_fish.external_platform.interaction_settings import InteractionSettings
        from fat_fish.external_platform.policy import Admission
        from fat_fish.external_platform.publication import PublicationStore
        from fat_fish.external_platform.video_interaction_publication import (
            FavoriteIntent, VideoInteractionPublication, VideoLikeIntent,
            WhaleDynamicLikePublisher, WhaleFavoritePublisher, WhaleVideoLikePublisher,
        )

        favorite = action == "favorite"
        dynamic = action == "like-dynamic"
        object_name = "公开动态" if dynamic else "视频"
        label = "收藏" if favorite else "点赞"
        cmd = "/bili " + action
        length_ok = len(args) >= 3 if favorite else len(args) == 2
        add = length_ok and args[0] == "add" and not message.media
        reconcile = len(args) in {1, 4} and args[0] == "reconcile"
        pending = args == ("pending",)
        status_only = not favorite and len(args) == 2 and args[0] == "status"
        if not (add or reconcile or pending or status_only):
            reason = " <理由>" if favorite else ""
            query = "" if favorite else f"、{cmd} status <已读{object_name}任务ID>"
            return f"用法：{cmd} add <已读{object_name}编号>{reason}{query}，或发送 {cmd} pending 查看核对命令。"
        account = os.getenv("FFA_BILI_BOT_UID") or ""
        folder = (os.getenv("FFA_BILI_FAVORITE_FOLDER_ID") or "") if favorite else None
        principal = admission.principal_id
        kind, build_publisher, proof_text = {
            "favorite": ("bilibili_favorite", WhaleFavoritePublisher, "已独立核验当前视频属于目标私有收藏夹。"),
            "like": ("bilibili_video_like", WhaleVideoLikePublisher, "已独立核验当前 Bot 对此视频的近期点赞。"),
            "like-dynamic": ("bilibili_dynamic_like", WhaleDynamicLikePublisher, "已独立核验当前 Bot 对此动态的点赞。"),
        }[action]

        read_only_receipt = pending or reconcile

        def owner_current():
            current = runtime.authorize(message)
            return (current is not None and current.role == Role.OWNER and current.principal_id == principal
                    and os.getenv("FFA_BILI_BOT_UID") == account
                    and (not favorite or read_only_receipt or os.getenv("FFA_BILI_FAVORITE_FOLDER_ID") == folder))

        if (not CommentIntent._id(account) or (favorite and not read_only_receipt and not CommentIntent._id(folder))
                or not await asyncio.to_thread(owner_current)):
            return f"当前主人会话或目标{label}配置未获准。"
        ledger = await asyncio.to_thread(PublicationStore, self.path.with_name("ffa-external-operations.db"))
        if pending or (reconcile and len(args) == 1):
            operation = (await asyncio.to_thread(ledger.oldest_unresolved_favorite, principal, account) if favorite else
                         await asyncio.to_thread(ledger.unresolved_video_interaction, principal, account, kind, folder))
            if not await asyncio.to_thread(owner_current):
                raise PermissionError("Video interaction scope changed")
            if operation is None:
                return f"当前没有待核对的{label}操作。"
            if pending:
                return f"有待核对的{label}操作。发送 {cmd} reconcile 即可核验。"
            ident, version, digest = operation
            args = ("reconcile", ident, str(version), digest)
        try:
            publisher = build_publisher(os.getenv("FFA_BILI_WHALE_CLI") or "",
                                        os.getenv("FFA_BILI_WHALE_PROFILE_DIR") or "", account)
        except ValueError:
            return "B 站连接尚未就绪，请检查肥鱼助手的 Bilibili 设置。"
        service = VideoInteractionPublication(ledger, publisher, kind)
        if reconcile:
            try:
                version = int(args[2])
                if favorite:
                    original = await asyncio.to_thread(ledger.draft, principal, args[1])
                    if (not original or original["version"] != version or original["digest"] != args[3]
                            or original["payload"].get("account") != account or original["payload"].get("kind") != kind
                            or not CommentIntent._id(folder := original["payload"].get("folder"))):
                        return "当前账号没有与该收藏对应的可核验记录。"
                status = await service.reconcile(principal, args[1], version, args[3], folder=folder,
                                                 authorize=owner_current)
            except ValueError:
                return f"请使用 {cmd} reconcile 核验当前待处理记录。"
            return {"succeeded": proof_text,
                    "not_submitted": "预检未取得发送授权，原操作已结案。"}.get(status, f"当前{label}状态待核对。")

        settings = InteractionSettings(self.path.with_name("ffa-external-policy.db"))

        def interaction():
            return settings.apply(Admission(authenticated=False))

        policy = await asyncio.to_thread(interaction)
        flag = "FFA_BILI_ENABLE_FAVORITE_PUBLICATION" if favorite else "FFA_BILI_ENABLE_LIKE_PUBLICATION"

        def may_add():
            current = interaction()
            return (owner_current() and os.getenv(flag) == "1" and current.enabled and current.revision == policy.revision)

        if add and not await asyncio.to_thread(may_add):
            return f"{label}提交需要开启实例能力及主人的互动总闸。"
        try:
            tasks = self._start_external_reads()
            if dynamic:
                intent = await asyncio.to_thread(tasks.verified_public_dynamic_target, message, principal, args[1])
            else:
                target = await asyncio.to_thread(tasks.verified_reply_target, message, principal, args[1])
                if target.comment_type != 1:
                    return f"{label}需要已读视频任务。"
                intent = (FavoriteIntent(target.target, target.oid, folder, message.text.split(maxsplit=4)[-1].strip())
                          if favorite else VideoLikeIntent(target.target, target.oid))
        except ValueError:
            return f"请提供当前私聊内已核验的{object_name}任务 ID{' 和不含敏感信息的收藏理由' if favorite else ''}。"
        if status_only:
            try:
                receipt = await publisher.membership(intent)
            except (OSError, ValueError):
                return f"当前无法核验{object_name}点赞状态。"
            if not await asyncio.to_thread(owner_current):
                raise PermissionError("Interaction scope changed")
            return {"present": proof_text, "absent": "已确认肥鱼助手没有点赞这条动态。"}.get(
                receipt.get("status"), "未确认近期点赞。",
            )
        operation = sha256(key(f"bili-{action}", account, folder or "", message.event_id).encode()).hexdigest()
        result = await service.add(principal, operation, intent, authorize=may_add)
        if not await asyncio.to_thread(owner_current):
            raise PermissionError("Video interaction scope changed")
        status = result["status"]
        if status == "succeeded":
            return proof_text
        if status == "already_present":
            return "目标私有收藏夹中已有此视频。" if favorite else proof_text
        if status == "not_submitted":
            return f"{label}预检未提交。"
        if status == "not_claimed":
            return f"当前操作未领占。可能已有待核验{label}或达到额度。"
        return f"{label}结果待核对。发送 {cmd} pending 可查看核对命令。"

    async def _bili_comment_command(self, runtime, message, admission, args, event, *, confirmed=False):
        from hashlib import sha256

        from fat_fish.external_platform.bili_comment_post import CommentIntent, WhaleCommentPublisher
        from fat_fish.external_platform.comment_publication import CommentPublication, comment_document
        from fat_fish.external_platform.publication import PublicationStore

        from fat_fish.external_platform.interaction_settings import InteractionSettings
        from fat_fish.external_platform.policy import Admission as ExternalAdmission

        policy = InteractionSettings(self.path.with_name("ffa-external-policy.db"))
        policy_reader = ExternalAdmission(authenticated=False)
        usage = ("/bili comment draft <已读任务ID> <正文>、/bili comment reply <评论样本任务ID> <评论ID> <正文>、"
                 "/bili comment edit <新正文> 或 /bili comment reconcile。审阅预览后发送 /confirm 或 /cancel。")
        principal = admission.principal_id
        action = args[0] if args else ""
        if action in {"approve", "send"} and not confirmed:
            return "请审阅最新完整预览后直接发送 /confirm。"
        if action != "reconcile" and not (await asyncio.to_thread(policy.apply, policy_reader)).enabled:
            return "B 站互动处于禁用模式。"
        actor = (principal, message.sender.storage_key)
        room = message.conversation.storage_key
        if message.media:
            return usage
        from fat_fish.communication.model import key

        receipt_scope = sha256(key("bili-comment", *actor, room).encode()).hexdigest()
        uid = os.getenv("FFA_BILI_BOT_UID") or ""
        preview_pending = None

        def authorized():
            current = runtime.authorize(message)
            return (current is not None and current.role == Role.OWNER and current.principal_id == principal
                    and (os.getenv("FFA_BILI_BOT_UID") or "") == uid
                    and (action != "send" or (os.getenv("FFA_BILI_ENABLE_COMMENT_PUBLICATION") == "1"
                                              and policy.apply(policy_reader).enabled))
                    and (preview_pending is None or self.pending.peek(actor, room) == preview_pending))

        if action == "send" and os.getenv("FFA_BILI_ENABLE_COMMENT_PUBLICATION") != "1":
            return "此实例尚未开启评论和回复的提交能力。"
        if not await asyncio.to_thread(authorized):
            raise PermissionError("Comment owner or Bot changed")
        ledger = await asyncio.to_thread(PublicationStore, self.path.with_name("ffa-external-operations.db"))
        if action == "reconcile" and len(args) == 1:
            recent = await asyncio.to_thread(ledger.scoped_submission, principal, receipt_scope, uid)
            if recent is None:
                return "当前私聊没有已提交的评论可供核验。"
            args = ("reconcile", *recent)
        if len(args) < 2:
            return usage
        operation = args[1]
        if action in {"send", "reconcile"} and len(args) == 4:
            if action == "reconcile" and not await asyncio.to_thread(
                    ledger.submission_scope_matches, principal, operation, receipt_scope):
                return "当前私聊没有这项可供核验的评论提交。"
            tools = Path(os.getenv("FFA_BILI_WHALE_CLI") or "")
            if not tools.is_absolute() or tools.name != "bili.mjs" or not tools.is_file():
                return "B 站连接尚未就绪，请检查肥鱼助手的 Bilibili 设置。"
            try:
                publisher = WhaleCommentPublisher(tools.parent, os.getenv("FFA_BILI_WHALE_PROFILE_DIR") or "", uid)
            except ValueError:
                return "B 站连接尚未就绪，请检查登录状态。"
            service = CommentPublication(ledger, publisher)
            version, digest = int(args[2]), args[3]
            if action == "send":
                from fat_fish.integrations.bilibili_read import read_target

                draft = await asyncio.to_thread(ledger.draft, principal, operation)
                if not draft or draft["payload"].get("kind") != "bilibili_comment":
                    return "当前没有可执行的有效确认。"
                interaction = await asyncio.to_thread(policy.apply, policy_reader)
                target_allowed = lambda: interaction.mode == "full"
                if interaction.mode == "restricted":
                    comments = self._start_external_reads().autonomous_comments
                    source = json.loads(await read_target(draft["payload"]["target"], public_only=True))
                    author = source.get("metadata", {}).get("author_id")
                    target_allowed = lambda: (source.get("authentication") == "anonymous"
                                              and comments.target_allowed(author))
                if not await asyncio.to_thread(target_allowed):
                    return "当前互动模式不允许在该内容下评论或回复。"
                result = await service.dispatch(
                    principal, operation, version, digest, receipt_scope=receipt_scope,
                    authorize=lambda: authorized() and policy.apply(policy_reader) == interaction and target_allowed(),
                )
            else:
                result = await service.reconcile(principal, operation, version, digest, authorize=authorized)
            if result == "succeeded" and await asyncio.to_thread(authorized):
                verified = await asyncio.to_thread(ledger.verified_submission, principal, operation, version, digest)
                if (verified and verified[0].get("kind") == "bilibili_comment"
                        and verified[2] == uid and CommentIntent._id(verified[1])):
                    return f"B 站评论已通过匿名公开回读独立核验（评论 ID {verified[1]}）。"
                return "尚无与当前评论版本匹配的已核验回执。"
            return {
                "not_submitted": "预检未提交。原操作不会重发。",
                "unknown": "评论结果待核对。可在此私聊发送 /bili comment reconcile 核验。",
            }.get(result, "当前没有可执行的有效确认。")

        latest = self.pending.peek(actor, room)
        if action == "edit":
            if latest is None or latest[1] != "bili-comment":
                return "当前私聊没有待确认的评论或回复可修改。"
            operation, previous_version, _, _ = latest[2]
        elif not ((action == "draft" and len(args) >= 3)
                  or (action == "reply" and len(args) >= 4) or (action == "preview" and len(args) == 2)):
            return usage
        self.pending.issue(actor, room, "bili-comment-preparing", (message.event_id,))
        preview_pending = self.pending.peek(actor, room)
        if action in {"draft", "reply"}:
            if not CommentIntent._id(uid) or message.media:
                return "请先连接肥鱼助手的 B 站账号，再发送纯文字。"
            tasks = self._start_external_reads()
            status = await asyncio.to_thread(tasks.status, message, principal, operation)
            result = status["result"] if status and status["state"] == "succeeded" else None
            if not result:
                return "此私聊没有可用的已读任务或评论样本。"
            source = result.get("source", {})
            sample = result.get("comments", result)
            coords = sample.get("comment_target") or {}
            if not coords and source.get("kind") == "video":
                coords = {"oid": result.get("metadata", {}).get("aid"), "type": 1}
            root = parent = None
            candidates = sample.get("purpose") == "reply_candidates"
            if candidates and action != "reply":
                return "回复候选任务只能用于起草对应的回复。"
            if action == "reply":
                parent = args[2]
                id_field = "comment_id" if candidates else "id"
                match = next((item for item in sample.get("items", ()) if item.get(id_field) == parent), None)
                if sample.get("status") != "sampled" or match is None:
                    return "评论 ID 必须来自本次已核验的评论样本。"
                root = match.get("thread_root") if candidates else sample.get("root") or parent
            body = bili_plain_text(message.text.split(maxsplit=4 if action == "draft" else 5)[-1])
            try:
                intent = CommentIntent(source.get("url"), coords.get("oid"), coords.get("type"), body, root, parent)
            except ValueError:
                return "无法核验评论目标、评论线程或正文。"
            operation = message.event_id
            def save():
                if not authorized():
                    raise PermissionError("Owner admission changed")
                origin = (self.memory_bridge.authorization_ref(message)
                          if self.memory_bridge.options().get("content_cards") is True else None)
                ledger.save(principal, operation, comment_document(intent, uid, experience_origin=origin), previous_version=0)

            await asyncio.to_thread(save)
        elif action == "edit":
            def edit():
                if not authorized():
                    raise PermissionError("Owner admission changed")
                draft = ledger.draft(principal, operation)
                if not draft or draft["payload"].get("kind") != "bilibili_comment":
                    return False
                values = draft["payload"]
                if values["account"] != uid or message.media:
                    return False
                body = bili_plain_text(message.text.split(maxsplit=3)[-1])
                if not body:
                    return False
                intent = CommentIntent(values["target"], values["oid"], values["comment_type"], body,
                                       values["root"], values["parent"])
                origin = (self.memory_bridge.authorization_ref(message)
                          if self.memory_bridge.options().get("content_cards") is True else None)
                ledger.save(principal, operation, comment_document(intent, uid, experience_origin=origin),
                            previous_version=previous_version)
                return True

            if not await asyncio.to_thread(edit):
                return "没有可以编辑的同账号评论草稿。"

        draft = await asyncio.to_thread(ledger.draft, principal, operation)
        if not draft or draft["payload"].get("kind") != "bilibili_comment":
            return "没有这份评论草稿。"
        values = draft["payload"]
        version, digest = draft["version"], draft["digest"]
        parent = f"\n回复根评论 {values['root']} · 目标评论 {values['parent']}" if values["root"] else ""
        preview = (f"B 站公开评论预览 · Bot {values['account']}\n{values['target']}{parent}\n"
                   f"{values['body']}\n\n请在 90 秒内发送 /confirm，或用 /cancel 取消。"
                   "可用 /bili comment edit <新正文> 修改。")
        if await self._send_command_receipt(
                event, None, preview, management=True, authorized=lambda: asyncio.to_thread(authorized)) != "submitted":
            return "预览送达未确认。请重新提出评论或回复请求。"
        artifact = ("text", sha256(preview.encode()).hexdigest())
        if (await asyncio.to_thread(authorized)
                and await asyncio.to_thread(ledger.previewed, principal, operation, version, digest, artifact=artifact)
                and self.pending.peek(actor, room) == preview_pending):
            self.pending.issue(actor, room, "bili-comment", (operation, version, digest, None))
        return None

    def _remember_bili_source(self, message, principal, url):
        scope = (principal, message.sender.storage_key, message.conversation.storage_key)
        self._recent_bili_sources[scope] = (time.monotonic(), url)
        self._recent_bili_sources.move_to_end(scope)
        if len(self._recent_bili_sources) > 128:
            self._recent_bili_sources.popitem(last=False)

    def _remember_bili_quote(self, event, message, admission):
        if message.conversation.kind is not ChatKind.PRIVATE or admission.role != Role.OWNER or not message.reply_to:
            return
        from fat_fish.integrations.bilibili_read import resolve
        from fat_fish.integrations.web_search import URL, explicit_link_read

        quote = event.get_extra("_ffa_verified_own_quote") or ""
        urls = URL.findall(quote)
        if (len(urls) == 1 and explicit_link_read(quote)
                and (source := resolve(urls[0])) is not None):
            self._remember_bili_source(message, admission.principal_id, source.url)

    def _remember_bili_preview_quote(self, actor, room, event, artifact, receipt):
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

    async def _publication_intent_context(self, slot, message, event, actor):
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

    async def _publication_followup(self, slot, message, event, actor, pending, allowed):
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

    async def _natural_bili_publication(self, runtime, message, admission, event, request, allowed, *,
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
        body = await generate_publication(self.context, event.unified_msg_origin, instruction, evidence=evidence,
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
        )
        preview = self.pending.peek(actor, room)
        expected = (message.event_id, 1) if previous is None else (operation, version + 1)
        if refs and preview and preview[1] == "bili-dynamic" and preview[2][:2] == expected:
            self._recent_publication_images.bind_draft(photo_scope, preview[2][:3], refs)
        return receipt

    def _queue_bili_publication_readback(self, runtime, message, operation, *, authorized, verify, receipt,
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
                            await runtime.send(message.sender, message.conversation, Outgoing("【系统】" + receipt),
                                               "bili-publication-verified:" + operation, recheck=allowed)
                            return
            except (TimeoutError, ConnectionError, LookupError, OSError, ValueError) as error:
                logger.info("Bilibili publication follow-up deferred (%s)", type(error).__name__)

        task = asyncio.create_task(deliver())
        self._bili_publication_readbacks[operation] = task
        task.add_done_callback(lambda _: self._bili_publication_readbacks.pop(operation, None))

    async def _recover_bili_publication_readback(self, ledger):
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

    async def _bili_publication_command(self, runtime, message, admission, args, event, *, generated=None,
                                        preparing=None, evidence=None, confirmed=False, recent_images=(),
                                        preview_format=None, ignore_word_attachment=False, prepared_images=None,
                                        source_allowed=None, visual_notice=False):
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
            status = await method(principal, operation, version, args[3], authorize=is_owner, **options)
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
                ledger.save(principal, operation, document, previous_version=previous, image=attached)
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

    async def _bili_dynamic_revision_command(self, runtime, message, admission, args, event, *, confirmed=False):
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

    async def _deliver_publication_preview(self, runtime, message, event, format, receipt, is_owner, *,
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

    @staticmethod
    def _bili_image_publication(ledger, *, for_send, owner=None):
        return PlatformGateway._bili_publication_service(ledger, for_send=for_send, image=True, owner=owner)

    @staticmethod
    def _bili_text_publication(ledger, *, for_send, owner=None):
        return PlatformGateway._bili_publication_service(ledger, for_send=for_send, image=False, owner=owner)

    @staticmethod
    def _bili_publication_service(ledger, *, for_send, image, owner=None):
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

    def _bili_daily_policy(self, runtime, message, principal, args, *, result_event=None):
        from datetime import datetime, time as daytime, timedelta, timezone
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
            revision = ledger.configure_daily(principal, authorize_owner=is_owner)
            return _settings_reply(result_event, "B 站自主日总结授权已关闭。", applied=True)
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
                _settings_reply(result_event, "", applied=True)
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

    async def _settings_command(self, runtime, message, admission, words, event):
        reply = self.chat_settings.command(event, message, admission, runtime.permissions,
                                           event.get_extra("_ffa_platform_authorize"))
        if words[0] in {"/websearch", "/webresearch"} and words[1:2] != ["sources"] and reply and "开启" in reply and "已关闭" not in reply:
            from fat_fish.integrations.deepseek_chatbot import session_application_key

            get_config = getattr(self.context, "get_config", None)
            if get_config:
                origin = event.unified_msg_origin
                settings = get_config(umo=origin).get("provider_settings", {})
                if not await session_application_key(self.context, origin, settings):
                    reply += " 当前实例尚未配置可用的 DeepSeek 搜索凭据。"
        return reply

    async def _new_command(self, runtime, message, admission, words, event):
        manager = getattr(self.context, "conversation_manager", None)
        if len(words) != 1 or message.conversation.kind is not ChatKind.PRIVATE:
            return "请在私聊发送 /new 开启新对话。"
        if manager is None or not event.get_extra("_ffa_platform_authorize")():
            return "当前无法开启新对话。"
        await manager.new_conversation(event.unified_msg_origin)
        return "已开启新对话。"

    async def _history_command(self, runtime, message, admission, words, event):
        receipts = self._recent_commands((admission.principal_id, message.conversation.storage_key))
        if words[1:] == ["all"]:
            reply = "\n".join(receipts)
        elif len(words) == 1:
            reply = "上一条指令 /" + receipts[-1] if receipts else ""
        else:
            reply = "用法：/history [all]"
        return reply or "当前会话没有可查询的近期指令回执"

    async def _help_command(self, runtime, message, admission, words, event):
        config = await asyncio.to_thread(self.chat_settings.read)
        return platform_help(message.conversation.kind is ChatKind.PRIVATE, admission, words[1:],
                             reminders=self.reminders is not None, registry=self.commands,
                             global_features=config.get("global_features"),
                             platform=message.conversation.provider.platform)

    async def _group_mode_command(self, runtime, message, admission, words, event):
        if message.conversation.kind is not ChatKind.GROUP or not runtime.permissions.can_moderate(admission):
            return "只有本群管理员可以设置群聊行为"
        if len(words) == 1:
            return f"本群模式：{admission.mode}；/groupmode mention|smart"
        modes = {"mention": "mention", "@": "mention", "@触发": "mention",
                 "smart": "smart", "智能": "smart", "智能插话": "smart"}
        if len(words) != 2 or words[1] not in modes:
            return "格式：/groupmode @触发|智能插话"
        actor = (admission.principal_id, message.sender.storage_key)
        self.pending.issue(actor, message.conversation.storage_key, "groupmode", (modes[words[1]],))
        return "90秒内发送 /confirm 确认本群模式变更"

    async def _undo_command(self, runtime, message, admission, words, event):
        if words[1:] in (["role"], ["globaladmin"]):
            return await self._undo_admin(runtime, message, admission, words[1])
        if len(words) == 2 and words[1] in {"personal", "naturalcommand", "websearch", "webresearch", "groupsettings"}:
            return self.chat_settings.undo_preference(words[1], message, admission, runtime.permissions,
                                                      event.get_extra("_ffa_platform_authorize"))
        key = message.sender.storage_key, message.conversation.storage_key
        entry = self._reminder_undo.pop(key, None) if len(words) == 1 or words[1:] in (["remind"], ["reminder"]) else None
        if entry and entry[0] > time.monotonic() and self.reminders is not None:
            access = ReminderAccess(runtime, message.conversation)
            return await asyncio.to_thread(self.reminders.undo, message.sender.subject, access, entry[1])
        return "当前会话没有可撤销的近期提醒操作。"

    async def _undo_admin(self, runtime, message, admission, command):
        actor = (admission.principal_id, message.sender.storage_key)
        scope = message.conversation.storage_key
        item = self.pending.peek(actor, scope)
        if not item:
            key = actor, scope
            recent = self._admin_undo.get(key)
            if recent is None:
                return "当前会话没有可撤销的近期管理员授权，请明确指定账号和范围"
            expires, room, target, expected, previous_role = recent
            if command == "globaladmin" and room is not None:
                return "当前会话没有可撤销的近期管理员授权，请明确指定账号和范围"
            if expires <= time.monotonic():
                self._admin_undo.pop(key, None)
                return "近期授权已过期或权限配置已有变化，请明确指定账号和范围"
            try:
                if room is None:
                    if admission.role != Role.OWNER:
                        return "当前权限不足，未执行"
                    revision = await asyncio.to_thread(runtime.identities.authorization_revision)
                    if revision != expected:
                        raise ValueError("Authorization changed after the grant")
                    self.pending.issue(actor, scope, "global-admin-undo", (target, expected, previous_role))
                    return f"撤销刚才授予 {target.subject} 的全局管理员权限。90秒内发送 /confirm"
                await asyncio.to_thread(runtime.identities.change_room_moderator, message.sender, room,
                                        target, grant=False, from_global=True, expected=expected)
            except (PermissionError, ValueError):
                return "近期授权已过期或权限配置已有变化，请明确指定账号和范围"
            self._admin_undo.pop(key, None)
            self.participation.rooms.pop((room.storage_key, 0), None)
            return f"已撤销 {target.subject} 在群 {room.peer} 的显式Bot管理员授权"
        _, operation, _, _ = item
        if operation not in {"scoped-moderator", "group-moderator", "global-admin", "global-admin-undo"}:
            return "当前待确认的是其他操作，管理员申请没有变更"
        if self.pending.consume_latest(actor, scope) is None:
            return "近期授权已过期或权限配置已有变化，请明确指定账号和范围"
        return "已取消刚才的管理员申请，权限没有变更"

    async def _reminder_command(self, runtime, message, admission, words, event):
        if self.reminders is None:
            return "当前未启用提醒服务。"
        access = ReminderAccess(runtime, message.conversation)
        args = words[1:]
        structured = event.get_extra("_ffa_natural", False)
        try:
            reply = await asyncio.to_thread(self.reminders.command, event, args, access, structured=structured)
        except ValueError:
            return "提醒时间、目标或内容无效。"
        if task := event.get_extra("_ffa_reminder_undo"):
            key = message.sender.storage_key, message.conversation.storage_key
            self._reminder_undo[key] = (time.monotonic() + 1800, task)
            self._reminder_undo.move_to_end(key)
            if len(self._reminder_undo) > 256:
                self._reminder_undo.popitem(last=False)
        return reply

    async def _dispatch_command(self, runtime, message, admission, command, event, allowed, *, pending=None):
        actor = (admission.principal_id, message.sender.storage_key)
        scope = message.conversation.storage_key
        name = "confirm" if command.name == "comfirm" else command.name
        args = list(command.args)
        if name in {"memory", "groupmemory"} and args in (["confirm"], ["cancel"]):
            item = self.pending.peek(actor, scope)
            if item and item[1] == "reset-memory":
                name, args = args[0], []
        if name in {"confirm", "cancel"} and isinstance(event, _ManagementEvent):
            if pending is None or self.pending.peek(actor, scope) != pending:
                return "待确认操作已变化，请重新核对。"
        if name == "undo":
            persona_names = {"persona", "globalpersona", "privatepersona", "grouppersona"}
            if not args:
                recent_persona, recent_setting = await asyncio.gather(
                    asyncio.to_thread(self.chat_settings.latest_persona_undo, admission.principal_id, scope),
                    asyncio.to_thread(self.chat_settings.latest_preference_undo, admission.principal_id, scope),
                )
                reminder = self._reminder_undo.get((message.sender.storage_key, scope))
                recent_reminder = (reminder[0] - 1800, "reminder") if reminder and reminder[0] > time.monotonic() else None
                latest = max(filter(None, (recent_persona, recent_setting, recent_reminder)), default=None)
                if latest and latest in (recent_persona, recent_setting):
                    args = [latest[1]]
            if len(args) == 1 and args[0] in persona_names:
                name, args = args[0], ["undo"]
        words = ["/" + name, *args]
        if isinstance(event, _ManagementEvent) or (name, tuple(args)) != (command.name, command.args):
            message = replace(message, text=" ".join(words))
            event.message_str = message.text
            event.set_extra("_ffa_message_event", message)
        try:
            current = await asyncio.to_thread(runtime.authorize, message)
            if current is None or current.principal_id != admission.principal_id:
                return "当前会话权限不足。"
            if args == ["help"]:
                return await self._help_command(runtime, message, current, ["/help", name], event)
            selected = Command(name, tuple(args))
            token = event.get_extra("_ffa_inbox_token")
            if token is not None and not is_lookup(selected):
                await asyncio.to_thread(self._onebot_inbox.mark_mutation, *token)
                event.set_extra("_ffa_mutating_tool_started", True)
            return await self.commands.dispatch(selected, current, allowed,
                                                builtin_args=(runtime, message, current, words, event))
        except PermissionError:
            return "当前会话权限不足。"
        except (OSError, sqlite3.Error, TypeError, ValueError) as exc:
            logger.warning("FFA management command failed (%s)", type(exc).__name__)
            return "指令执行失败，无法确认结果。"

    async def _send_command_receipt(self, event, command, receipt, *, management=False, authorized=None, on_reply=None):
        split = command is not None and command.name in {"remind", "reminder"} and command.args[-1:] != ("help",)
        sent = False
        for line in receipt.splitlines() if split else (receipt,):
            if not line.strip():
                continue
            result = event.plain_result("【系统】" + line)
            if management:
                event.set_extra("_ffa_management_receipt_result", result)
                event.set_extra("_ffa_management_receipt_acked", False)
                event.set_extra("_ffa_management_receipt_authorized", authorized)
            try:
                if authorized is not None and not await authorized():
                    return "partial" if sent else "not_submitted"
                response = await event.send(result)
                if management and not event.get_extra("_ffa_management_receipt_acked"):
                    return "partial" if sent else "not_submitted"
                if on_reply is not None:
                    on_reply(response)
                sent = True
            except NotSubmitted:
                if not management:
                    raise
                return "partial" if sent else "not_submitted"
            except Exception as exc:
                if not management:
                    raise
                logger.warning("FFA management receipt delivery uncertain (%s)", type(exc).__name__)
                return "partial" if sent else "unknown"
            finally:
                if management:
                    event.set_extra("_ffa_management_receipt_result", None)
                    event.set_extra("_ffa_management_receipt_authorized", None)
        return "submitted" if sent else "not_submitted"

    def _bind_management(self, runtime, message, admission, event, allowed, explicit_reminder, pending):
        room = message.conversation
        private = room.kind is ChatKind.PRIVATE
        if not private and room.bot not in message.mentions:
            return
        scope = admission.principal_id if private else room.storage_key
        receipt_key = admission.principal_id, room.storage_key

        async def execute(command, *, visible=True):
            selected = command
            if command.name in {"confirm", "cancel"} and pending is None:
                receipt = "当前消息发出时没有待确认的操作。"
            else:
                command_event = _ManagementEvent(event, message)
                command_event.set_extra("_ffa_expected_pending", pending)
                reply = await self._dispatch_command(runtime, message, admission, selected, command_event, allowed,
                                                     pending=pending)
                event.set_extra("_ffa_persona_changed", command_event.get_extra("_ffa_persona_changed", False))
                receipt = "\n".join(filter(None, (*command_event.replies, reply))) or "程序没有返回可确认的执行结果。"
            if not visible:
                return receipt[:4000]
            return receipt

        async def deliver(command, receipt):
            delivery = await self._send_command_receipt(event, command, receipt, management=True)
            if delivery == "submitted":
                self._record_command(receipt_key, ["/" + command.name, *command.args], receipt)
            event.set_extra("_ffa_management_done", delivery != "not_submitted")
            persona = command.name in {"persona", "globalpersona", "privatepersona", "grouppersona"} or (
                command.name == "undo" and (not command.args or command.args[0] in {
                    "persona", "globalpersona", "privatepersona", "grouppersona",
                }))
            applied = event.get_extra("_ffa_persona_changed")
            event.set_extra("_ffa_persona_denied", bool(persona and not applied))
            event.set_extra("_ffa_management_followup", delivery == "submitted" and (not persona or applied))
            timeline = event.get_extra("_ffa_lark_latency")
            if timeline is not None:
                timeline.management_receipt = delivery
            return delivery

        event.set_extra("_ffa_management_turn", ManagementTurn(
            event, self.commands, message, allowed,
            lambda: feature_enabled(self.chat_settings.read(), "naturalcommand", scope),
            execute, explicit_reminder=explicit_reminder, deliver=deliver, confirmation_pending=pending is not None,
        ))

    async def _memory_command(self, runtime, message, admission, words, event):
        if words[:2] == ["/memory", "reset"] or (
                message.conversation.kind is ChatKind.GROUP and words[:2] == ["/groupmemory", "reset"]):
            try:
                return self._memory_reset(event, message, admission, words)
            except PermissionError:
                return "当前范围未启用记忆或权限不足。"
        return await self.memory_bridge.command(event, message, admission, words)

    async def _role_command(self, runtime, message, admission, words, event):
        command, *args = words
        if command not in {"/role", "/confirm", "/cancel", "/globaladmin", "/blacklist"}:
            return None
        if command == "/role" and args[:1] == ["global"]:
            command, args = "/globaladmin", args[1:]
        room = message.conversation
        if (room.kind is ChatKind.GROUP and len(args) == 1
                and (command == "/blacklist" and args[0] in {"add", "remove"}
                     or command == "/role" and args[0] in {"moderator-add", "moderator-remove"})):
            targets = [subject for subject in message.mentions if subject not in {room.bot, "all"}]
            if len(targets) != 1:
                return "请明确 @ 一位成员，或输入成员账号。"
            args.append(targets[0])
        global_admin_request = command == "/globaladmin" and args[:1] in (["add"], ["remove"])
        if command == "/blacklist" and message.conversation.kind is ChatKind.GROUP:
            room = message.conversation
            if not runtime.permissions.can_moderate(admission):
                return "全局黑名单由主人在私聊管理；群黑名单由本群Bot管理员管理"
            if args in (["help"], ["帮助"]):
                return "/blacklist list：查看本群黑名单\n/blacklist add 账号：添加\n/blacklist remove 账号：移除"
            try:
                if not args or args == ["list"]:
                    entries = await asyncio.to_thread(runtime.identities.room_blocked_accounts, message.sender, room)
                    if not args:
                        return f"本群黑名单数量：{len(entries)}\n用 /blacklist help 查看操作"
                    return "本群黑名单：" + ("、".join(entries) or "暂无")
                if len(args) == 2 and args[0] in {"add", "remove"}:
                    target = Account(room.provider, args[1])
                    await asyncio.to_thread(runtime.identities.change_room_block, message.sender, room,
                                            target, blocked=args[0] == "add")
                    return "已更新本群黑名单。"
            except (PermissionError, ValueError):
                return "权限不足或目标账号无效。"
            return "用 /blacklist help 查看当前场景的格式"
        if command == "/globaladmin" and args[:1] in (["add"], ["remove"]):
            if admission.role != Role.OWNER:
                return "只有主人可以任免全局管理员。"
            role = "admin" if args[0] == "add" else "member"
            args = ["grant", message.sender.provider.platform, message.sender.provider.instance, *args[1:], role]
            command = "/role"
        if command == "/blacklist" and args[:1] in (["add"], ["remove"]):
            role = "blocked" if args[0] == "add" else "member"
            args = ["grant", message.sender.provider.platform, message.sender.provider.instance, *args[1:], role]
            command = "/role"
        if command in {"/globaladmin", "/blacklist"}:
            if admission.role < Role.ADMIN or message.conversation.kind != ChatKind.PRIVATE:
                return "请在授权私聊使用 list、add 或 remove。"
            if args in (["help"], ["帮助"]):
                return f"{command} list · {command} add|remove 账号"
            if args != ["list"] and (command != "/blacklist" or args):
                return f"用法：{command} list|add|remove"
            wanted = Role.ADMIN if command == "/globaladmin" else Role.BLOCKED
            accounts = await asyncio.to_thread(runtime.identities.accounts_with_role, message.sender.provider, wanted)
            if not args:
                return f"全局黑名单数量：{len(accounts)}\n用 /blacklist help 查看操作"
            title = "全局管理员" if command == "/globaladmin" else "全局黑名单"
            return title + "：" + ("、".join(account.subject for account in accounts) or "暂无")
        scope = message.conversation.storage_key
        actor = (admission.principal_id, message.sender.storage_key)
        latest = self.pending.peek(actor, scope)
        if (command in {"/confirm", "/cancel"} and event is not None
                and event.get_extra("_ffa_confirmation_captured")):
            if event.get_extra("_ffa_confirmation_at_arrival") != latest:
                return "待确认操作已变化或过期，请重新核对。"
        if (command == "/confirm" and not args and latest
                and latest[1] in {"bili-dynamic", "bili-dynamic-revision", "bili-dynamic-preparing",
                                  "bili-comment", "bili-comment-preparing"}):
            if isinstance(event, _ManagementEvent):
                return "请在原会话直接发送 /confirm 确认 B 站操作。"
            if latest[1].endswith("-preparing"):
                return "预览尚未完成，请看完预览再发送 /confirm。"
            if admission.role != Role.OWNER or room.kind is not ChatKind.PRIVATE:
                return "请由主人在原私聊确认 B 站操作。"
            from fat_fish.external_platform.publication import PublicationStore

            operation, version, digest, _ = latest[2]
            self._editable_bili_word_previews.pop((actor, scope), None)
            self.pending.consume_latest(actor, scope)
            principal = admission.principal_id

            def approve():
                current = runtime.authorize(message)
                if (current is None or current.role != Role.OWNER or current.principal_id != principal
                        or self.pending.peek(actor, scope) is not None):
                    return False
                remaining = latest[3] - self.pending.clock()
                if remaining <= 0:
                    return False
                ledger = PublicationStore(self.path.with_name("ffa-external-operations.db"))
                return ledger.approve(principal, operation, version, digest, message.event_id,
                                      expires=ledger.clock() + remaining)

            if not await asyncio.to_thread(approve):
                return "预览已变化或过期，未提交 B 站操作。"
            handler = {
                "bili-comment": self._bili_comment_command,
                "bili-dynamic-revision": self._bili_dynamic_revision_command,
                "bili-dynamic": self._bili_publication_command,
            }[latest[1]]
            return await handler(
                runtime, message, admission, ("send", operation, str(version), digest), event, confirmed=True)
        if command in {"/confirm", "/cancel"} and isinstance(event, _ManagementEvent):
            expected = event.get_extra("_ffa_expected_pending")
            if expected is None or self.pending.peek(actor, scope) != expected:
                return "待确认操作已变化，请重新核对。"
        if command == "/role":
            if not args:
                scope_role = " 本群具有机器人管理权限。" if admission.room_moderator else ""
                return f"当前角色：{Role(admission.role).label}。" + scope_role
            if args == ["undo"]:
                return await self._undo_admin(runtime, message, admission, "role")
            if args in (["help"], ["帮助"]):
                return platform_help(message.conversation.kind is ChatKind.PRIVATE, admission, ["role"],
                                     reminders=self.reminders is not None, registry=self.commands,
                                     platform=message.conversation.provider.platform)
            if message.conversation.kind is ChatKind.GROUP and len(args) == 2 and args[0] in {"add", "remove"}:
                return "获准群的成员可直接对话。限制成员请使用 /blacklist add 或 /blacklist remove。"
            if message.conversation.provider.platform == "qq" and args[0] in {
                    "add", "remove", "set", "moderator-add", "moderator-remove"}:
                return "QQ 群机器人管理资格由 QQ 群主、群管理员和肥鱼助手全局管理员身份决定。"
            if args[0] in {"add", "remove", "set", "list"} and (
                    event.get_extra("_ffa_natural") or message.conversation.kind is ChatKind.PRIVATE
                    or args[0] == "set" or len(args) > 2):
                return await self._scoped_role(runtime, message, admission, actor, scope, args)
            if message.conversation.kind == ChatKind.GROUP and args[:1] in (["moderator-add"], ["moderator-remove"]):
                if len(args) != 2 or not runtime.permissions.is_global_admin(admission):
                    return "群管理员任免需要全局管理权限和明确的目标账号。"
                target = Account(message.sender.provider, args[1])
                self.pending.issue(actor, scope, "group-moderator", (target, args[0] == "moderator-add"))
                return "请在 90 秒内发送 /confirm 确认群管理员变更。"
            if args[:1] == ["list"] and message.conversation.kind == ChatKind.GROUP:
                if not runtime.permissions.can_moderate(admission):
                    return "当前账号无权查看群成员授权。"
                return await self._scoped_role(runtime, message, admission, actor, scope, args)
            if (message.conversation.kind != ChatKind.PRIVATE or admission.role < Role.ADMIN
                    or len(args) != 5 or args[0] != "grant" or args[-1] not in {"member", "admin", "blocked"}):
                return "授权用法：/role grant 平台 实例 账号 member|admin|blocked，需在获准的私聊确认。"
            try:
                target = Account(ProviderId(platform_name(args[1]), args[2]), args[3])
            except ValueError:
                return "目标平台、实例或账号无效。"
            role = Role[args[-1].upper()]
            if role == Role.ADMIN and admission.role != Role.OWNER:
                return "只有主人可以任免全局管理员。"
            self.pending.issue(actor, scope, "global-admin" if global_admin_request else "grant-role", (target, role))
            return "请在 90 秒内发送 /confirm，或使用 /cancel 取消。"
        if command == "/cancel":
            if args:
                return "取消操作不接受参数。"
            had_word_preview = self._editable_bili_word_previews.pop((actor, scope), None)
            if self.pending.consume_latest(actor, scope) is None and not had_word_preview:
                return "当前没有有效的待确认操作。"
            return "已取消待确认操作。"
        pending = self.pending.consume_latest(actor, scope) if not args else None
        if not pending:
            return "没有待确认的操作，或操作已过期。"
        if pending[0] == "grant-role" and admission.role < Role.ADMIN:
            return "当前授权不足，权限未修改。"
        if pending[0] == "global-admin" and admission.role != Role.OWNER:
            return "只有主人可以管理全局管理员"
        if pending[0] == "global-admin-undo":
            target, expected, previous_role = pending[1]
            if admission.role != Role.OWNER:
                return "只有主人可以管理全局管理员"
            try:
                await asyncio.to_thread(runtime.identities.provision, message.sender, target, previous_role,
                                        expected=expected)
            except (PermissionError, ValueError):
                return "近期授权已过期或权限配置已有变化，请明确指定账号和范围"
            self._admin_undo.pop((actor, scope), None)
            return f"已撤销 {target.subject} 的全局管理员权限"
        if pending[0] == "unlink":
            try:
                target, principal = pending[1]
                await asyncio.to_thread(runtime.identities.unlink, message.sender, target,
                                        expected_principal=principal)
            except PermissionError:
                return "绑定状态或权限已变化，账号未解绑。"
            return "已解绑目标账号。"
        if pending[0] == "reset-memory":
            bridge = self.memory_bridge
            scope = bridge.scope(message.conversation, admission.principal_id)
            if (scope,) != pending[1] or bridge.runtime is None:
                return "当前范围已变化或记忆不可用。"
            if scope.kind == "group" and not admission.room_moderator:
                return "当前权限不足，记忆未清除。"
            await bridge.runtime.erase(scope)
            if scope.kind == "private":
                await bridge.runtime.erase(bridge.public_scope(admission.principal_id))
            return "已清除当前范围的长期记忆。"
        if message.conversation.provider.platform == "qq" and pending[0] in {"group-moderator", "scoped-moderator"}:
            return "QQ 群机器人管理资格随 QQ 或肥鱼助手全局管理身份更新。"
        if pending[0] == "group-moderator":
            target, grant = pending[1]
            try:
                await asyncio.to_thread(runtime.identities.change_room_moderator, message.sender,
                                        message.conversation, target, grant=grant, from_global=True)
            except PermissionError:
                return "当前授权不足，群管理员未修改。"
            return "已更新本群管理员。"
        if pending[0] == "scoped-moderator":
            room, target, grant = pending[1]
            try:
                revision = await asyncio.to_thread(runtime.identities.change_room_moderator, message.sender,
                                                   room, target, grant=grant, from_global=True)
            except (PermissionError, ValueError):
                return "当前授权不足，群管理员未修改。"
            self.participation.rooms.pop((room.storage_key, 0), None)
            if grant and revision is not None:
                self._save_admin_undo(actor, scope, room, target, revision)
            return f"已{'授予' if grant else '撤销'} {target.subject} 在群 {room.peer} 的Bot管理权限"
        if pending[0] == "room-admission":
            room, grant = pending[1]
            try:
                await asyncio.to_thread(runtime.identities.change_room_admission, message.sender, room, grant=grant)
            except PermissionError:
                return "当前权限不足，群准入未修改。"
            self.participation.rooms.pop((room.storage_key, 0), None)
            return "已更新群准入。"
        if pending[0] == "groupmode":
            try:
                await asyncio.to_thread(runtime.identities.change_room_mode, message.sender,
                                        message.conversation, pending[1][0])
            except PermissionError:
                return "只有本群管理员可以设置群聊行为"
            self.participation.rooms.pop((scope, 0), None)
            return "已更新本群的回复模式。"
        target, role = pending[1]
        try:
            if pending[0] == "global-admin" and role == Role.ADMIN:
                previous, revision = await asyncio.to_thread(runtime.identities.provision, message.sender, target, role,
                                                             capture_revision=True)
                if previous != Role.ADMIN:
                    self._save_admin_undo(actor, scope, None, target, revision, previous)
            else:
                await asyncio.to_thread(runtime.identities.provision, message.sender, target, role)
        except PermissionError:
            return "当前授权不足，权限未修改。"
        return f"已将目标账号的角色设为{role.label}。"

    def _save_admin_undo(self, actor, scope, room, target, revision, previous_role=None):
        key = actor, scope
        self._admin_undo[key] = time.monotonic() + 900, room, target, revision, previous_role
        self._admin_undo.move_to_end(key)
        if len(self._admin_undo) > 512:
            self._admin_undo.popitem(last=False)

    async def _scoped_role(self, runtime, message, admission, actor, scope, args):
        room = message.conversation
        operation = args[0]
        if room.provider.platform == "qq":
            if operation == "list":
                return "授权群由 QQ 群主、QQ 群管理员和肥鱼助手全局管理员管理。"
            return "QQ 群机器人管理资格随 QQ 或肥鱼助手全局管理身份更新。"
        if operation == "list" and len(args) in {1, 2}:
            if len(args) == 1 and room.kind is ChatKind.PRIVATE:
                return "请指定要查询的群号。"
            try:
                target_room = room if len(args) == 1 else Conversation(
                    room.provider, room.bot, ChatKind.GROUP, args[1], args[1])
                members = await asyncio.to_thread(runtime.identities.room_moderators, message.sender, target_room)
            except (PermissionError, ValueError):
                return "当前账号无权查看群管理员。"
            return "本群Bot管理员：" + ("、".join(members) or "暂无")
        if not runtime.permissions.is_global_admin(admission):
            return "授权由主人管理；群管理员不能为任何群授予管理权限"
        if operation == "remove" and len(args) == 3 and args[2] == "all":
            try:
                target = Account(room.provider, args[1])
                affected = await asyncio.to_thread(runtime.identities.remove_room_moderator_grants,
                                                   message.sender, room.provider, room.bot, target)
            except (PermissionError, ValueError):
                return "当前权限不足或目标账号无效"
            for address in affected:
                self.participation.rooms.pop((address, 0), None)
            return f"已撤销该账号在 {len(affected)} 个群的Bot管理员身份"
        aliases = {"管理员": True, "admin": True, "l2": True, "2": True, "普通好友": False,
                   "好友": False, "friend": False, "default": False, "l1": False, "1": False}
        if operation == "set" and len(args) in {3, 4} and args[2].lower() in aliases:
            grant, subject, groups = aliases[args[2].lower()], args[1], args[3:]
        elif operation in {"add", "remove"} and len(args) in {2, 3}:
            grant, subject, groups = operation == "add", args[1], args[2:]
        else:
            return "用 /role help 查看当前场景的授权格式"
        if (not groups and room.kind is ChatKind.PRIVATE) or groups == ["all"]:
            return "请明确指定已批准的群号和有效账号。"
        try:
            target = Account(room.provider, subject)
            target_room = room if not groups or (room.kind is ChatKind.GROUP and groups[0] == room.peer) else Conversation(
                room.provider, room.bot, ChatKind.GROUP, groups[0], groups[0])
        except ValueError:
            return "请明确指定已批准的群号和有效账号。"
        self.pending.issue(actor, scope, "scoped-moderator", (target_room, target, grant))
        return "90秒内发送 /confirm 确认群管理员变更"

    async def _room_command(self, runtime, message, admission, words, event=None):
        if not runtime.permissions.is_global_admin(admission):
            return "群开放范围只由主人管理"
        if words[1:] in (["help"], ["帮助"]):
            return "/whitelist list：查看授权群\n/whitelist add 群号：添加\n/whitelist remove 群号：移除"
        if len(words) == 1 or words == ["/whitelist", "list"]:
            try:
                rooms = await asyncio.to_thread(runtime.identities.rooms_for_admin, message.sender)
            except PermissionError:
                return "当前权限不足。"
            if len(words) == 1:
                return f"授权群数量：{len(rooms)}\n用 /whitelist help 查看操作"
            return "授权群：" + ("、".join(rooms) or "暂无")
        if len(words) != 3 or words[1] not in {"add", "remove"}:
            return "用法：/whitelist add|remove 当前平台群号"
        original = message.conversation
        try:
            room = Conversation(original.provider, original.bot, ChatKind.GROUP, words[2], words[2])
        except ValueError:
            return "群号无效。"
        actor = (admission.principal_id, message.sender.storage_key)
        self.pending.issue(actor, original.storage_key, "room-admission", (room, words[1] == "add"))
        return "请在 90 秒内发送 /confirm 确认群准入变更。"

    def _memory_reset(self, event, message, admission, words):
        if len(words) != 2 or (message.conversation.kind != ChatKind.PRIVATE and not admission.room_moderator):
            return "只能在已授权的当前记忆范围申请重置。"
        bridge = self.memory_bridge
        if bridge.runtime is None:
            raise PermissionError("Memory unavailable")
        scope = bridge.scope(message.conversation, admission.principal_id)
        actor = (admission.principal_id, message.sender.storage_key)
        self.pending.issue(actor, message.conversation.storage_key, "reset-memory", (scope,))
        return "请在 90 秒内发送 /confirm 清除当前范围的记忆，或使用 /cancel 取消。"

    def communication(self):
        if self.runtime is None:
            self.runtime = CommunicationRuntime(
                IdentityDirectory(self.path.with_name(IDENTITY_DATABASE)),
                self.path.with_name("ffa-communication.seen.db"),
                on_delivery=self.memory_bridge.provider_sent,
                on_retraction=self.memory_bridge.provider_retracted,
                on_context_delivery=self._record_program_receipt,
            )
        return self.runtime

    def bili_memory_authorized(self, account, room, principal):
        service = self._external_dm
        return service is not None and service.memory_authorized(self.communication(), account, room, principal)

    def _bili_read_dm_revision(self, message, principal):
        service = self._external_dm
        if (service is None or not self.bili_memory_authorized(message.sender, message.conversation, principal)
                or not service.inbox.source_current(message)):
            return None
        return service.live_dm(self.communication(), message.conversation.peer)

    async def _configured_provider(self, runtime, address, bot):
        slot = runtime.connections.get(address)
        if slot is not None:
            if slot.state == "start_failed" and slot.provider.bot == bot:
                await runtime.enable(address)
            return
        if self.context is not None:
            await self.registry.ensure(runtime, address, bot, self._provider_context(address))

    def _provider_context(self, address):
        native = self.context

        async def send_native(origin, message):
            if origin.partition(":")[0] != address.instance:
                raise PermissionError("Native route belongs to another provider instance")
            return await native.send_message(origin, message)

        return ProviderContext(
            lambda: native.get_platform_inst(address.instance), send_native,
            private_dir=self.path.parent, retract_native=self.retract,
            retraction_source=self.memory_bridge.retraction_source,
        )

    def _configured_bili_dm(self, configured):
        from fat_fish.external_platform.bili_access import BiliAccessStore
        from fat_fish.external_platform.bili_dm_reply import WhalePrivatePublisher
        from fat_fish.external_platform.bili_inbox import BiliInbox
        from fat_fish.external_platform.bili_poller import BiliDmService, WhalePrivateReader

        if os.getenv("FFA_BILI_ENABLE_PRIVATE_CHAT") != "1":
            return None
        entries = [(address, bot) for address, (definition, bot, _) in configured.items()
                   if definition.provider_id == "bilibili-inbox"]
        uid = os.getenv("FFA_BILI_BOT_UID")
        if len(entries) != 1 or entries[0][1] != uid:
            raise ValueError("One configured DM Bot must match the FFA Bot UID")
        address, bot = entries[0]
        cli = Path(os.getenv("FFA_BILI_WHALE_CLI") or "")
        profile = os.getenv("FFA_BILI_WHALE_PROFILE_DIR") or ""
        if not cli.is_absolute() or cli.name != "bili.mjs" or not cli.is_file():
            raise ValueError("Fixed BiliWhale tools required")
        access = BiliAccessStore(self.path.with_name("ffa-external-policy.db"), bot)
        reader = WhalePrivateReader(tools=cli.parent, profile=profile, bot=bot)
        publisher = WhalePrivatePublisher(tools=cli.parent, profile=profile, bot=bot)

        def active():
            return (not self._stopping
                    and os.getenv("FFA_BILI_ENABLE_PRIVATE_CHAT") == "1"
                    and os.getenv("FFA_BILI_BOT_UID") == uid)

        async def authorized(instance, bot, peer):
            return instance == address.instance and bot == uid and peer != uid and active()

        async def chat(message, admission, allowed):
            await self._dispatch_bili_chat(message, admission, allowed, publisher, reader)

        async def binding_receipt(account, body, allowed):
            from fat_fish.external_platform.bili_access import BiliRole, resolve_bili_identity

            identity = await asyncio.to_thread(
                resolve_bili_identity, self.communication(), bot, account.subject,
                authenticated=True, provider=address)
            suffix = ("主人私信每 5 分钟检查一次。" if identity.role == BiliRole.OWNER
                      else "此私信仅用于确认绑定。日常聊天请回到原平台。")
            body = f"{body} {suffix}"
            ident, timestamp = await publisher.reply(account.subject, body, allowed)
            return await reader.verify_reply(account.subject, ident, body, timestamp)

        async def task_reply(runtime, message, admission, body, allowed):
            from fat_fish.communication.model import NativeReplyReceipt

            peer = message.conversation.peer
            intake_reply_at = await asyncio.to_thread(
                runtime.seen.delivery_receipt_time, f"reply:{message.conversation.storage_key}",
                f"{message.event_id}:1",
            )
            await publisher.wait_for_reply_gap(intake_reply_at, allowed, clock=runtime.seen.clock)
            native = None

            async def submit(authorize):
                nonlocal native

                async def fence():
                    if not await asyncio.to_thread(allowed):
                        return False
                    try:
                        authorize()
                    except asyncio.CancelledError:
                        return False
                    return True

                native = await publisher.reply(peer, body, fence)
                return NativeReplyReceipt(native[0], False)

            async def verify(receipt):
                return (native is not None and receipt.message_id == native[0]
                        and await reader.verify_reply(peer, native[0], body, native[1]))

            async def after_submit(receipt):
                if isinstance(receipt, NativeReplyReceipt) and receipt.verified:
                    runtime.record_context_delivery(admission.principal_id, message.conversation, body)

            return await runtime.reply(message, admission, "bili-read", submit, check_on_submit=True,
                                       commit=allowed, verify_receipt=verify, after_submit=after_submit, persistent=True)

        return BiliDmService(instance=address.instance, access=access,
                             inbox=BiliInbox(self.path.with_name("ffa-bilibili-inbox.db")),
                             fetch_page=reader.fetch, authorize_scope=authorized, handle=chat,
                             binding_reader=reader.binding_proofs, binding_receipt=binding_receipt,
                             binding_enabled=active, native=True, interval=15, task_reply=task_reply)

    async def _platform_invite(self, runtime, message, admission, platform, subject, action="start"):
        route = runtime.identity_binding_routes.get(platform_name(platform))
        if route is None or not route.binding_enabled():
            return "此实例未启用该平台的指定账号绑定。"
        if not route.valid_binding_target(subject):
            return "请提供有效的平台账号。"
        provider = route.binding_provider
        bot = route.binding_bot
        slot = runtime.connections.get(provider)
        if slot is None or not slot.enabled or slot.provider.bot != bot:
            return "目标平台的机器人当前不可用。"
        target = Account(provider, subject)

        def manage():
            return runtime.scoped_identity_invitation(
                message, admission, target, route.binding_context,
                lambda: slot.enabled and slot.provider.bot == bot and route.binding_enabled(),
                lambda: route.binding_allowed(subject), action, ttl=route.binding_timeout)

        response, token = await asyncio.to_thread(manage)
        if token is None:
            return response
        return f"请在 {route.binding_timeout} 秒内用指定账号向肥鱼助手（B 站 UID {bot}）发私信。绑定验证码：/link {token}"

    async def _dispatch_bili_chat(self, message, admission, allowed, publisher, reader):
        from fat_fish.adapters.bili_astrbot_native import create_chat_event

        if self.context is None or not await allowed():
            return
        completion = asyncio.get_running_loop().create_future()
        event = create_chat_event(message, publisher, reader, completion)
        event.set_extra("_ffa_bili_transport_live", lambda: not completion.done() and
                        self.bili_memory_authorized(message.sender, message.conversation, admission.principal_id))
        self.context.get_event_queue().put_nowait(event)
        try:
            await asyncio.wait_for(completion, timeout=100)
        except TimeoutError:
            event.stop_event()
            logger.warning("Bilibili shared chat pipeline timed out")

    async def _settings_owner_source(self, runtime, event_id, *, wait_for_refresh=True):
        account = await asyncio.to_thread(runtime.identities.owner_account)
        if account is None:
            return None
        principal = await asyncio.to_thread(runtime.identities.principal_id, account)
        latest = self._desktop_bili_owner_message
        if latest is not None:
            current = await asyncio.to_thread(runtime.authorize, latest)
            if current and current.role == Role.OWNER and current.principal_id == principal:
                return replace(latest, message_id=event_id, text="", media=()), current
        qq_accounts = []
        for address, slot in tuple(runtime.connections.items()):
            if address.platform == "qq" and slot.enabled:
                peers = await asyncio.to_thread(runtime.identities.accounts_for, principal, address)
                qq_accounts.extend((peer, slot) for peer in peers)
        if len(qq_accounts) != 1:
            return None
        peer, slot = qq_accounts[0]
        room = Conversation(peer.provider, slot.provider.bot, ChatKind.PRIVATE, peer.subject, peer.subject)
        source = MessageEvent(room, peer, event_id, 0, "")
        current = await asyncio.to_thread(runtime.authorize, source)
        if current is None:
            refresh = getattr(slot.provider, "refresh_delivery_access", None)
            now = time.monotonic()
            if (refresh is not None and now >= self._desktop_bili_native_probe
                    and (self._desktop_owner_refresh is None or self._desktop_owner_refresh.done())):
                self._desktop_bili_native_probe = now + 60

                async def refresh_owner():
                    try:
                        if await runtime.ready_for_push(room):
                            await asyncio.wait_for(refresh(peer, room, runtime.identities), timeout=4)
                    except (LookupError, OSError, RuntimeError, ValueError):
                        pass

                self._desktop_owner_refresh = asyncio.create_task(refresh_owner())
            if not wait_for_refresh or self._desktop_owner_refresh is None:
                return None
            await asyncio.shield(self._desktop_owner_refresh)
            current = await asyncio.to_thread(runtime.authorize, source)
        if current and current.role == Role.OWNER and current.principal_id == principal:
            return source, current
        return None

    def _desktop_bili_values(self, principal, store):
        from fat_fish.external_platform.dsh_bili_settings import desktop_values
        from fat_fish.external_platform.interaction_settings import InteractionSettings
        from fat_fish.external_platform.policy import Admission
        from fat_fish.external_platform.publication import PublicationStore

        bot = os.getenv("FFA_BILI_BOT_UID")
        from fat_fish.persona.chat_settings import FEATURES, SHARED_ASSISTANT

        settings = self.chat_settings.read()
        interests = settings.get("external_interests", {})
        assistant = interests.get("bot", {})
        interaction = InteractionSettings(self.path.with_name("ffa-external-policy.db"))
        publication = PublicationStore(self.path.with_name("ffa-external-operations.db"))
        values = desktop_values(
            interests={"mine": interests.get("user", {}).get(principal, {}),
                       "bot": assistant.get(SHARED_ASSISTANT, assistant.get(bot, {}))},
            interaction=interaction.apply(Admission(authenticated=True, owner=True)),
            exploration=store.plan(bot) if store and bot else None,
            owner_exploration=store.plan(bot, kind="owner") if store and bot else None,
            recommendation=store.recommendation_plans(principal).get(principal) if store else None,
            daily=publication.daily_policy(principal), watch=store.reply_watch(bot) if store and bot else None,
            now=store.clock() if store else time.time(),
        )
        runtime = self.communication()
        owner = runtime.identities.owner_account()
        platforms = []
        for address, slot in runtime.connections.copy().items():
            if owner and address.platform in {"qq", "lark"} and slot.enabled:
                platforms.append({
                    "key": key(address.platform, address.instance), "label": ("QQ" if address.platform == "qq" else "飞书") + " · " + address.instance,
                    "groups": runtime.identities.rooms_for_admin(owner, provider=address)[:100],
                    "blocked": [account.subject for account in runtime.identities.accounts_with_role(address, Role.BLOCKED)][:100],
                })
        values["reply-policy"] = interaction.replies()
        values["chat"] = {"platforms": platforms, "features": {name: settings.get("global_features", {}).get(name) is True
                                       for name in FEATURES},
                          "persona": settings.get("global_persona_notes", "")}
        return values

    def _desktop_list_labels(self, runtime, values):
        cache = getattr(self, "_desktop_list_names", {})
        self._desktop_list_names = cache

        async def refresh(address, resolve, groups, accounts):
            try:
                found = await asyncio.wait_for(resolve(groups, accounts), 4)
                cache[address] = (groups, accounts, time.monotonic() + 120, *found)
            except (OSError, RuntimeError, ValueError, AttributeError, ImportError):
                old = cache.get(address, (None, None, 0, {}, {}))
                cache[address] = (groups, accounts, time.monotonic() + 30, *old[3:])
            finally:
                self._desktop_label_refresh.pop(address, None)

        for platform in values["chat"]["platforms"]:
            address = next((addr for addr in runtime.connections.copy()
                            if key(addr.platform, addr.instance) == platform["key"]), None)
            slot = runtime.connections.get(address)
            resolve = getattr(getattr(slot, "provider", None), "policy_labels", None)
            groups, accounts = tuple(platform["groups"]), tuple(platform["blocked"])
            names = cache.get(address, (None, None, 0, {}, {}))
            if (callable(resolve) and (groups or accounts) and address not in self._desktop_label_refresh
                    and (names[:2] != (groups, accounts) or names[2] <= time.monotonic())):
                self._desktop_label_refresh[address] = asyncio.create_task(refresh(address, resolve, groups, accounts))
            for field, ids, labels in (("groups", groups, names[3]), ("blocked", accounts, names[4])):
                platform[field] = [{"id": ident, "name": " ".join(str(labels.get(ident, "")).split())[:80]}
                                   for ident in ids]

    async def _desktop_local_setting(self, runtime, request, account, principal, source):
        """Apply local preferences without requiring a chat platform to be online."""
        from types import SimpleNamespace

        from fat_fish.external_platform.interaction_settings import InteractionSettings
        from fat_fish.external_platform.policy import Admission as ExternalAdmission
        from fat_fish.persona.chat_settings import SHARED_ASSISTANT

        def still_owner():
            return (runtime.identities.owner_account() == account
                    and runtime.identities.principal_id(account) == principal)

        command = request.command
        if request.section == "platform-access":
            _, action, platform, kind, subject = command
            items = [(address, slot) for address, slot in runtime.connections.copy().items() if slot.enabled
                     and address.platform in {"qq", "lark"} and key(address.platform, address.instance) == platform]
            if len(items) != 1 or kind not in {"groups", "blocked"} or not await asyncio.to_thread(still_owner):
                raise PermissionError("Invalid desktop platform admission request")
            address, slot = items[0]
            if kind == "groups":
                room = Conversation(address, slot.provider.bot, ChatKind.GROUP, subject, subject)
                await asyncio.to_thread(runtime.identities.change_room_admission, account, room,
                                        grant=action == "add", desktop_owner=True)
            else:
                target = Account(address, subject)
                revision = await asyncio.to_thread(runtime.identities.authorization_revision)
                _, role = await asyncio.to_thread(runtime.identities.resolve_principal, target)
                if action == "add" and role != Role.BLOCKED:
                    await asyncio.to_thread(runtime.identities.provision, account, target, Role.BLOCKED,
                                            expected=revision)
                elif action == "remove" and role == Role.BLOCKED:
                    await asyncio.to_thread(runtime.identities.provision, account, target, Role.VISITOR,
                                            expected=revision)
            return "名单已更新。"
        if request.section == "chat":
            room = Conversation(account.provider, account.subject, ChatKind.PRIVATE, account.subject, account.subject)
            message = MessageEvent(room, account, request.request_id, 0, "/" + " ".join(command))
            return await asyncio.to_thread(
                self.chat_settings.command, SimpleNamespace(set_extra=lambda *_: None), message,
                SimpleNamespace(role=Role.OWNER, principal_id=principal), runtime.permissions, still_owner,
            )
        if request.section in {"bot", "mine"}:
            kind = "bot" if request.section == "bot" else "user"
            subject = (os.getenv("FFA_BILI_BOT_UID") or SHARED_ASSISTANT) if kind == "bot" else principal
            action = command[2] if len(command) >= 3 else "list"
            await asyncio.to_thread(
                self.chat_settings.configure_external_interest, kind, subject, action, " ".join(command[3:]),
                source=request.request_id, authorize=still_owner,
            )
            return "兴趣设置已保存。"
        if not await asyncio.to_thread(still_owner):
            raise PermissionError("The desktop owner changed")
        settings = InteractionSettings(self.path.with_name("ffa-external-policy.db"))
        if request.section == "reply-policy":
            await asyncio.to_thread(self._save_bili_reply_policy, settings, command[2:], authorize=still_owner)
            return "B 站自动回复策略已保存。"
        mode = command[-1] if len(command) == 2 else None
        mode = "restricted" if mode == "on" else mode
        origin = None
        if source:
            message, _ = source
            origin = {"room": message.conversation.storage_key, "sender": message.sender.subject,
                      "principal": principal, "since": int(time.time())}
        policy = await asyncio.to_thread(settings.apply, ExternalAdmission(authenticated=True, owner=True),
                                         mode, source=origin)
        return "B 站互动模式已设置为" + {"off": "禁用", "restricted": "受限", "full": "完全"}[policy.mode] + "。"

    def _desktop_health_snapshot(self, runtime):
        configured = self.registry.configured()
        active = [slot.provider for address, slot in runtime.connections.copy().items()
                  if address.platform == "lark" and slot.enabled]
        feishu = "disabled"
        if any(address.platform == "lark" for address in configured):
            feishu = "offline"
            for provider in active:
                adapter = provider.context.platform_instance()
                if getattr(adapter, "bot_open_id", None) != provider.bot:
                    continue
                if getattr(adapter, "connection_mode", "") == "webhook":
                    feishu = "unknown"
                else:
                    conn = getattr(getattr(adapter, "client", None), "_conn", None)
                    if getattr(getattr(conn, "state", None), "name", None) == "OPEN":
                        feishu = "ready"
                        break

        dm = self._external_dm
        bili = "disabled"
        if dm:
            bili = "ready" if dm.last_verified_poll and time.monotonic() - dm.last_verified_poll <= max(
                60, dm.owner_poll_interval + dm.interval) else "unknown"
        elif os.getenv("FFA_BILI_BOT_UID"):
            bili = "unknown"
        reads = self._external_reads
        worker = getattr(getattr(reads, "scheduler", None), "executor", None)
        return {"pid": os.getpid(), "qq_configured": any(address.platform == "qq" for address in configured),
                "feishu": feishu, "bilibili": bili, "runtime": getattr(worker, "startup_readiness", "disabled"),
                "runtime_reason": getattr(worker, "startup_readiness_reason", "runtime_not_configured")}

    async def _desktop_bili_settings(self, mailbox):
        from types import SimpleNamespace

        runtime = self.communication()
        features = {
            key: os.getenv("FFA_BILI_ENABLE_" + suffix) == "1"
            for key, suffix in {
                "私信": "PRIVATE_CHAT", "公开评论": "COMMENT_PUBLICATION", "文字动态": "TEXT_PUBLICATION",
                "图文动态": "IMAGE_PUBLICATION", "编辑动态": "DYNAMIC_EDIT", "删除动态": "DYNAMIC_DELETE",
                "点赞": "LIKE_PUBLICATION", "收藏": "FAVORITE_PUBLICATION",
            }.items()
        }
        status_commands = {
            "interaction": ("interact",), "mine": ("interest", "mine"), "bot": ("interest", "bot"),
            "schedule": ("schedule",), "owner-exploration": ("schedule", "owner"),
            "daily-recommendation": ("daily-recommendation",), "recommend": ("recommend", "status"), "policy": ("policy",),
            "reply-watch": ("reply-watch",),
        }
        local_sections = {"chat", "bot", "mine", "interaction", "reply-policy", "platform-access"}
        next_status = 0
        while not self._stopping:
            try:
                request = await asyncio.to_thread(mailbox.claim)
                now = time.monotonic()
                if request or now >= next_status:
                    source = await self._settings_owner_source(
                        runtime, request.request_id if request else "dsh-settings-status",
                        wait_for_refresh=bool(request and request.section not in local_sections))
                    owner = await asyncio.to_thread(runtime.identities.owner_account)
                    principal = await asyncio.to_thread(runtime.identities.principal_id, owner) if owner else None
                    receipt, accepted = None, False
                    outcome = _DesktopSettingEvent()
                    if request and principal is not None and request.section in local_sections:
                        try:
                            receipt = await self._desktop_local_setting(runtime, request, owner, principal, source)
                            accepted = True
                            outcome = _DesktopSettingEvent(True, "applied")
                        except (ValueError, PermissionError):
                            receipt = "设置未保存。请检查账号是否已验证，以及当前权限或设置是否已变化。"
                            outcome.code = "not_authorized"
                    elif request and source is not None:
                        message, admission = source
                        receipt = await self._bili_command(runtime, message, admission, ("/bili", *request.command),
                                                           outcome)
                        if request.action == "status" and outcome.code == "rejected":
                            outcome.code = "read"
                        accepted = outcome.applied or outcome.code == "read"
                    elif request:
                        receipt = "没有可用的主人私聊。连接聊天平台后可设置需要发送回执的日程。"
                        outcome.code = "owner_conversation_unavailable"
                    status = {}
                    if source is None:
                        status["owner"] = ("主人私聊暂不可用。聊天设置仍可保存。" if principal else
                                           "请先配置肥鱼助手的主人身份。")
                    else:
                        message, admission = source
                        for name, command in status_commands.items():
                            status[name] = await self._bili_command(runtime, message, admission, ("/bili", *command),
                                                                    SimpleNamespace())
                    store = self._external_reads.store if self._external_reads else None
                    values = (await asyncio.to_thread(self._desktop_bili_values, principal, store)
                              if principal else None)
                    if values:
                        self._desktop_list_labels(runtime, values)
                    health = self._desktop_health_snapshot(runtime)
                    await asyncio.to_thread(mailbox.state, status, features, settings=values, health=health)
                    if request:
                        await asyncio.to_thread(mailbox.finish, request, accepted, receipt or "设置请求已处理。",
                                                code=outcome.code, applied=outcome.applied)
                    next_status = now + 10
            except Exception as exc:
                # A claimed mutation may already have committed. The next mailbox
                # pass reports it as unknown and refreshes state without replaying it.
                logger.info("FFA desktop Bilibili settings unavailable (%s)", type(exc).__name__)
                next_status = 0
                await asyncio.sleep(1)
            await asyncio.sleep(0.15)

    async def start_configured(self):
        self._stopping = False
        if self._identity_cleanup_runner is None:
            self._identity_cleanup_runner = asyncio.create_task(self._recover_principal_cleanup())
        try:
            configured = self.registry.configured()
            bili_enabled = os.getenv("FFA_BILI_RUNTIME_DISABLED") != "1"
            selection = os.getenv("FFA_DESKTOP_PLATFORM_SELECTION")
            enabled = set(selection.split(",")) if selection is not None else None
            configured = {
                address: spec for address, spec in configured.items()
                if (bili_enabled or address.platform != "bilibili")
                and (enabled is None or address.platform not in {"qq", "lark", "bilibili"}
                     or address.platform in enabled)
            }
            if configured:
                runtime = self.communication()
                await asyncio.to_thread(runtime.seen.open)
                await runtime.recover_replies()
                await asyncio.gather(*(self._configured_provider(runtime, address, instance[1])
                                       for address, instance in configured.items()
                                       if instance[0].provider_id != "astrbot"
                                       or self.context.get_platform_inst(address.instance) is not None))
                if self._onebot_recovery is None and any(address.platform == "qq" for address in configured):
                    self._onebot_recovery = asyncio.create_task(self._recover_onebot())
            if self._external_dm is None:
                try:
                    self._external_dm = self._configured_bili_dm(configured)
                except (OSError, ValueError, sqlite3.Error) as exc:
                    logger.warning("Bilibili private chat setup unavailable (%s)", type(exc).__name__)
            if self._external_dm is not None:
                self._external_dm.start(self.communication())
            if bili_enabled and configured and (self.path.with_name("ffa-external-reads.db").exists()
                               or self.path.with_name("ffa-dsh-runtime.json").is_file()
                               or (sys.platform.startswith("linux") and os.getenv("FFA_DSH_READONLY_LAUNCHER"))
                               or (os.getenv("FFA_BILI_BOT_UID")
                                   and self.path.with_name("ffa-external-operations.db").exists())):
                self._start_external_reads()
            from fat_fish.external_platform.dsh_bili_settings import BiliSettingsMailbox

            mailbox = BiliSettingsMailbox(self.path.with_name("ffa-dsh-bili-settings"))
            if self._desktop_bili_settings_runner is None and mailbox.available():
                self._desktop_bili_settings_runner = asyncio.create_task(self._desktop_bili_settings(mailbox))
        except (AttributeError, KeyError, OSError, PermissionError, TypeError, ValueError, sqlite3.Error) as exc:
            logger.warning("FFA provider initialization skipped (%s)", type(exc).__name__)

    async def stop_configured(self):
        self._stopping = True
        if self._identity_cleanup_runner is not None:
            # An SQLite operation already running in a worker thread survives task cancellation.
            self._identity_cleanup_wake.set()
            await asyncio.gather(self._identity_cleanup_runner, return_exceptions=True)
            self._identity_cleanup_runner = None
        if self._desktop_bili_settings_runner is not None:
            self._desktop_bili_settings_runner.cancel()
            await asyncio.gather(self._desktop_bili_settings_runner, return_exceptions=True)
            self._desktop_bili_settings_runner = None
        refreshes = tuple(self._desktop_label_refresh.values())
        if self._desktop_owner_refresh is not None:
            refreshes += (self._desktop_owner_refresh,)
        for task in refreshes:
            task.cancel()
        if refreshes:
            await asyncio.gather(*refreshes, return_exceptions=True)
        self._desktop_owner_refresh = None
        self._desktop_bili_owner_message = None
        notifications = (*self._discovery_replies.values(), *self._bili_publication_readbacks.values())
        for pending in notifications:
            pending.cancel()
        if notifications:
            await asyncio.gather(*notifications, return_exceptions=True)
        if self._external_dm is not None:
            await self._external_dm.close()
        if self._external_reads is not None:
            await self._external_reads.scheduler.close()
            self._external_reads = None
        if self._onebot_recovery is not None:
            self._onebot_recovery.cancel()
            await asyncio.gather(self._onebot_recovery, return_exceptions=True)
            self._onebot_recovery = None
        pipelines = self._native_pipelines - {asyncio.current_task()}
        if pipelines:
            _, pending = await asyncio.wait(pipelines, timeout=20)
            for pipeline in pending:
                pipeline.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        if self.runtime is not None:
            if await self.runtime.stop_all():
                await asyncio.to_thread(self.runtime.seen.close)
                self.runtime = None

    async def retract(self, provider, native_event):
        """Route a native withdrawal from a registered adapter to the verified runtime."""
        if self._stopping:
            raise PermissionError("Gateway is stopping")
        runtime = self.communication()
        slot = runtime.connections.get(provider)
        if slot is None or not slot.enabled:
            raise PermissionError("Inactive retraction provider")
        convert_retraction = getattr(slot.provider, "convert_retraction", None)
        if Capability.RETRACT not in slot.provider.capabilities or not callable(convert_retraction):
            raise NotImplementedError("Message retraction is unavailable")
        notice = convert_retraction(native_event)
        if not isinstance(notice, MessageRetraction) or notice.conversation.provider != provider:
            raise ValueError("Retraction provider mismatch")
        refresh = getattr(slot.provider, "refresh_delivery_access", None)
        if refresh and notice.conversation.kind is ChatKind.PRIVATE:
            if not await slot.provider.verify_retraction(notice):
                raise PermissionError("Unverified provider recall")
            await refresh(notice.actor, notice.conversation, runtime.identities)
        result = await runtime.retract(notice)
        room_key = notice.conversation.storage_key
        self.participation.rooms.pop((room_key, 0), None)
        self.group_media.forget(room_key)
        self.chat_turns.retract(notice)
        from fat_fish.integrations.web_search import forget_web_history

        forget_web_history(notice.conversation.storage_key)
        return result

    async def _recover_principal_cleanup(self):
        while not self._stopping:
            self._identity_cleanup_wake.clear()
            try:
                identities = self.communication().identities
                for principal, remaining in await asyncio.to_thread(identities.pending_principal_cleanup):
                    if self._stopping:
                        return
                    await self._clean_retired_principal(identities, principal, remaining)
            except (OSError, ValueError, sqlite3.Error) as exc:
                logger.warning("Retired identity cleanup unavailable (%s)", type(exc).__name__)
            if self._stopping:
                return
            try:
                await asyncio.wait_for(self._identity_cleanup_wake.wait(), timeout=15)
            except TimeoutError:
                pass

    async def _clean_retired_principal(self, identities, principal, remaining):
        async def scheduled_searches():
            queue = self.path.with_name("ffa-external-reads.db")
            if queue.is_file():
                from fat_fish.tasks.store import TaskStore

                await asyncio.to_thread(lambda: TaskStore(queue).erase_recommendations(principal))
            return True

        async def reminders():
            if self.reminders is not None:
                await asyncio.to_thread(self.reminders.erase_principal, principal)
                return True
            return not (self.path.parent.parent / "data/plugin_data/fat_fish_reminders/reminders.sqlite3").exists()

        async def settings():
            await asyncio.to_thread(self.chat_settings.erase_principal, principal)
            return True

        for bit, clean in ((1, settings), (2, scheduled_searches), (4, reminders),
                           (8, lambda: self.memory_bridge.erase_private_principal(principal))):
            if self._stopping:
                return
            if remaining & bit:
                try:
                    if await clean():
                        await asyncio.to_thread(identities.finish_principal_cleanup, principal, bit)
                except (OSError, ValueError, sqlite3.Error, RuntimeError) as exc:
                    logger.warning("Retired identity cleanup will retry (%s)", type(exc).__name__)

    async def _identity_command(self, runtime, message, event):
        text = message.text.strip()
        match = IDENTITY_REQUEST.match(text)
        if match is None or text.split()[1:] == ["help"]:
            return False
        event.stop_event()
        if message.conversation.kind is not ChatKind.PRIVATE:
            return True
        account = await runtime.verify_account(message)
        if account is None:
            return True
        args = text.split()[1:]
        command = match[1].lower()
        scope = "identity-command"
        if not runtime.seen.begin_delivery(scope, message.event_id):
            return True
        try:
            try:
                if command == "owner" and not args:
                    token = await asyncio.to_thread(runtime.identities.issue_owner_challenge, account)
                    response = "请在此私聊于 5 分钟内发送 /owner " + token
                elif command == "invite" and not args:
                    token = await asyncio.to_thread(runtime.identities.issue_platform_link, account)
                    response = "请在另一个平台的机器人私聊中于 5 分钟内发送 /link " + token
                elif command == "invite" and (len(args) == 2 or
                                                (len(args) == 3 and args[2] in {"status", "cancel"})):
                    admission = await asyncio.to_thread(runtime.authorize, message)
                    if admission is None or admission.role < Role.MEMBER or message.media or message.reply_to:
                        raise PermissionError("Binding requires an admitted private account")
                    response = await self._platform_invite(runtime, message, admission, *args)
                elif command in {"owner", "link"} and len(args) == 1 and re.fullmatch(r"[A-Za-z0-9_-]{43}", args[0]):
                    if command == "owner":
                        await asyncio.to_thread(runtime.identities.confirm_owner_challenge, account, args[0])
                    else:
                        previous = await asyncio.to_thread(runtime.identities.confirm_platform_link, account, args[0])
                        if previous is not None:
                            self._identity_cleanup_wake.set()
                    response = IDENTITY_VERIFIED
                elif command == "unlink" and len(args) == 1:
                    response = await self._prepare_identity_unlink(runtime, message, args)
                else:
                    response = "账号操作格式有误。"
            except PlatformAccountAlreadyLinked:
                response = "你已绑定该平台的账号，请先用 /unlink 解除原绑定。"
            except (PermissionError, ValueError):
                response = "账号操作未完成，请核对授权、邀请和当前账号。"
            await runtime.identity_reply(message, account, lambda: event.send(event.plain_result("【系统】" + response)))
        except BaseException:
            runtime.seen.finish_delivery(scope, message.event_id, "unknown")
            raise
        runtime.seen.finish_delivery(scope, message.event_id, "completed")
        return True

    async def _prepare_identity_unlink(self, runtime, message, args):
        account = message.sender
        identities = runtime.identities
        principal, role = await asyncio.to_thread(identities.resolve_principal, account)
        if not principal or role < Role.MEMBER:
            raise PermissionError("Unlink requires an admitted account")
        labels = {"qq": "QQ", "lark": "飞书", "bilibili": "B 站"}
        platform = platform_name(args[0])
        accounts = await asyncio.to_thread(identities.platform_accounts, principal, platform)
        if not accounts:
            return "你没有在这个平台绑定账号。"
        if len(accounts) != 1:
            return "这个平台有多条历史绑定，请联系管理员核对后再解绑。"
        target, = accounts
        actor = (principal, account.storage_key)
        self.pending.issue(actor, message.conversation.storage_key, "unlink", (target, principal))
        label = labels.get(target.provider.platform, target.provider.platform)
        return f"将解绑 {label} 账号 {target.subject}。请在 90 秒内发送 /confirm 确认。"

    async def _group_whitelist_command(self, runtime, message, event):
        room = message.conversation
        if (room.kind is not ChatKind.GROUP or room.bot not in message.mentions
                or not runtime.accepts(message) or message.media or message.reply_to):
            return False
        words = message.text.strip().lower().split()
        if words not in (["/whitelist", "add"], ["/whitelist", "remove"], ["/confirm"], ["/cancel"]):
            return False
        principal, role = await asyncio.to_thread(runtime.identities.resolve_principal, message.sender)
        if role != Role.OWNER or await asyncio.to_thread(runtime.identities.is_room_blocked, room, message.sender):
            return False
        actor, scope = (principal, message.sender.storage_key), room.storage_key
        confirming = words[0] in {"/confirm", "/cancel"}
        pending = self.pending.peek(actor, scope)
        if confirming and (not pending or pending[1] != "room-admission"):
            return False
        event.stop_event()
        if not runtime.seen.begin_delivery("group-whitelist-command", message.event_id):
            return True
        try:
            if not confirming:
                self.pending.issue(actor, scope, "room-admission", (room, words[1] == "add"))
                reply = "请在 90 秒内于本群 @机器人并发送 /confirm 确认群准入变更。"
            elif words[0] == "/cancel":
                self.pending.consume_latest(actor, scope)
                reply = "已取消待确认操作。"
            else:
                action = self.pending.consume_latest(actor, scope)
                if action is None:
                    reply = "待确认操作已过期。"
                else:
                    target, grant = action[1]
                    try:
                        await asyncio.to_thread(runtime.identities.change_room_admission, message.sender, target, grant=grant)
                    except PermissionError:
                        reply = "当前授权不足，群准入未修改。"
                    else:
                        self.participation.rooms.pop((scope, 0), None)
                        reply = "已更新群准入。"
            if runtime.accepts(message):
                fresh, fresh_role = await asyncio.to_thread(runtime.identities.resolve_principal, message.sender)
                if fresh == principal and fresh_role == Role.OWNER:
                    await event.send(event.plain_result("【系统】" + reply))
        except BaseException:
            runtime.seen.finish_delivery("group-whitelist-command", message.event_id, "unknown")
            raise
        runtime.seen.finish_delivery("group-whitelist-command", message.event_id, "completed")
        return True

    async def queue_onebot(self, adapter, payload):
        arrived = time.monotonic()
        address = ProviderId("qq", adapter.metadata.id)
        bot = str(payload.get("self_id", ""))
        configured = self.registry.configured().get(address)
        if self._stopping or configured is None or configured[1] != bot:
            return
        peer = payload.get("group_id") if payload.get("message_type") == "group" else payload.get("user_id")
        message_id = payload.get("message_id")
        if peer is None or message_id is None:
            logger.warning("OneBot inbox rejected an event without message or peer identity")
            return
        token = (address.instance, bot, json.dumps([payload["message_type"], str(peer), str(message_id)]))
        if token in self._onebot_pending:
            return
        if len(self._onebot_pending) >= self._onebot_inbox.capacity:
            logger.warning("OneBot inbox rejected an event because the dispatcher is full")
            return
        self._onebot_pending.add(token)
        try:
            admitted = await asyncio.to_thread(self._onebot_inbox.store, *token, payload)
            if admitted is InboxAdmission.STORED:
                if await self._dispatch_onebot(adapter, payload, token, arrived=arrived):
                    return
            elif admitted is not InboxAdmission.DUPLICATE:
                logger.warning("OneBot inbox rejected an event (%s)", admitted.name)
        except BaseException:
            self._onebot_pending.discard(token)
            raise
        self._onebot_pending.discard(token)

    async def _dispatch_onebot(self, adapter, payload, token, *, replay=False, arrived=None):
        message = await adapter.convert_message(payload)
        if message is None:
            await asyncio.to_thread(self._onebot_inbox.finish, *token)
            return False
        if replay and type(payload.get("time")) is int and 0 <= payload["time"] < 2**63:
            message.timestamp = payload["time"]
        event = adapter.create_event(message)
        if arrived is not None:
            event.set_extra("_ffa_ingress_monotonic", arrived)
        event.set_extra("_ffa_inbox_token", token)
        event.set_extra("_ffa_inbox_replay", replay)
        adapter.commit_event(event)
        return True

    async def _recover_onebot(self):
        while True:
            if self._onebot_inbox.path.exists():
                from aiocqhttp import Event

                for address, slot in tuple(self.communication().connections.items()):
                    if address.platform != "qq" or not slot.enabled:
                        continue
                    try:
                        if not await slot.provider.healthy():
                            continue
                        adapter = self.context.get_platform_inst(address.instance)
                        rows = await asyncio.to_thread(self._onebot_inbox.pending, address.instance, slot.provider.bot)
                    except (AttributeError, OSError, sqlite3.Error):
                        logger.exception("OneBot inbox could not load pending events")
                        continue
                    for event_id, payload in rows:
                        token = (address.instance, slot.provider.bot, event_id)
                        if token in self._onebot_pending or self._stopping:
                            continue
                        self._onebot_pending.add(token)
                        try:
                            native = Event.from_payload(payload)
                            if native is None:
                                logger.error("OneBot inbox retained an invalid stored event")
                            elif await self._dispatch_onebot(adapter, native, token, replay=True):
                                continue
                        except asyncio.CancelledError:
                            self._onebot_pending.discard(token)
                            raise
                        except Exception as exc:
                            logger.warning("OneBot inbox replay deferred (%s)", type(exc).__name__)
                        self._onebot_pending.discard(token)
            await asyncio.sleep(5)

    async def run(self, event, downstream):
        token = event.get_extra("_ffa_inbox_token")
        native_completion = event.get_extra("_ffa_bili_native_completion")
        task = asyncio.current_task()
        try:
            if self._stopping:
                event.set_extra("_ffa_inbox_retry", True)
                event.stop_event()
                return None
            self._native_pipelines.add(task)
            result = await self._run_event(event, downstream)
            if token is not None and not event.get_extra("_ffa_inbox_retry"):
                await asyncio.to_thread(self._onebot_inbox.finish, *token)
            return result
        finally:
            self._native_pipelines.discard(task)
            if token is not None:
                self._onebot_pending.discard(token)
            if native_completion is not None and not native_completion.done():
                native_completion.set_result(None)

    async def _run_event(self, event, downstream):
        arrived = event.get_extra("_ffa_ingress_monotonic")
        if arrived is None:
            arrived = asyncio.get_running_loop().time()
        try:
            message = convert(event)
        except (AttributeError, KeyError, TypeError, ValueError):
            event.stop_event()
            return None
        text = message.text.strip()
        item = None
        qq_material = message.conversation.provider.platform == "qq" and bool(message.media)
        if ((text or qq_material) and not text.startswith("/") and (not message.media or qq_material)
                and not message.reply_to and not event.get_extra("_ffa_external_envelope")):
            item = self.chat_turns.receive(message, event, arrived)
        try:
            return await self._run(event, downstream, message, arrived, item)
        finally:
            self.chat_turns.resolve(item)

    async def _qq_friend_notice(self, runtime, event, message):
        event.stop_event()
        _, role = await asyncio.to_thread(runtime.identities.resolve_principal, message.sender)
        if role == Role.BLOCKED or not runtime.accepts(message):
            return
        scope = "qq-friend-notice"
        if not await asyncio.to_thread(runtime.seen.begin_delivery, scope, message.event_id):
            return
        state = "unknown"
        try:
            owners = await asyncio.to_thread(runtime.identities.accounts_with_role,
                                              message.sender.provider, Role.OWNER)
            contact = "。好友申请请联系主人 QQ：" + owners[0].subject if owners else ""
            send = getattr(runtime.connections[message.conversation.provider].provider, "send_friend_notice", None)
            text = "请先添加机器人为 QQ 好友" + contact + "。"
            if send is None:
                await event.send(event.plain_result(text))
            else:
                await send(event, message, text)
            state = "completed"
        except Exception as exc:
            logger.info("QQ friend notice could not be delivered (%s)", type(exc).__name__)
        finally:
            await asyncio.to_thread(runtime.seen.finish_delivery, scope, message.event_id, state)

    async def _observe_new_account(self, runtime, message):
        if not runtime.accepts(message) or await asyncio.to_thread(runtime.identities.principal_id, message.sender):
            return False
        if message.conversation.kind is ChatKind.GROUP:
            await asyncio.to_thread(runtime.identities.observe, message.sender, room=message.conversation)
            return True
        account = await runtime.verify_account(message)
        if account is None:
            return False
        await asyncio.to_thread(runtime.identities.observe, account)
        return True

    async def _run(self, event, downstream, message, arrived, item):
        if self._stopping:
            event.set_extra("_ffa_inbox_retry", True)
            event.stop_event()
            return None
        admission = None
        timeline = event.get_extra("_ffa_lark_latency", None)
        if timeline is not None:
            timeline.mark("T2")
        try:
            runtime = self.communication()
            await self._configured_provider(runtime, message.conversation.provider, message.conversation.bot)
            slot = runtime.connections.get(message.conversation.provider)
            if event.get_extra("_ffa_inbox_token") is not None and (slot is None or not slot.enabled):
                event.set_extra("_ffa_inbox_retry", True)
                event.stop_event()
                return None
            if event.get_extra("_ffa_bili_native_completion") is not None:
                transport = event.get_extra("_ffa_bili_transport_live")
                if transport is None or not await asyncio.to_thread(transport):
                    event.stop_event()
                    return None
                ingress = await asyncio.to_thread(runtime.seen.delivery, "ingress", message.event_id)
                if ingress == "processing":
                    reply_state = await asyncio.to_thread(
                        runtime.seen.delivery, "reply:" + message.conversation.storage_key, message.event_id + ":1")
                    await runtime.finish_receive_async(
                        message, "uncertain" if reply_state or message.text.lstrip().startswith("/") else "retryable")
            if event.get_extra("_ffa_inbox_replay"):
                token = event.get_extra("_ffa_inbox_token")
                if await asyncio.to_thread(self._onebot_inbox.mutation_started, *token):
                    await runtime.finish_receive_async(message, "uncertain")
                    logger.warning("OneBot inbox skipped replay of an interrupted management mutation")
                    event.stop_event()
                    return None
                reply_state = await asyncio.to_thread(
                    runtime.seen.delivery, "reply:" + message.conversation.storage_key, message.event_id + ":1",
                )
                if reply_state in {"submitted", "uncertain", "unknown"}:
                    await runtime.finish_receive_async(
                        message, "completed" if reply_state == "submitted" else "uncertain",
                    )
                    event.stop_event()
                    return None
                if await asyncio.to_thread(runtime.seen.delivery, "ingress", message.event_id) == "processing":
                    await runtime.finish_receive_async(message, "retryable")
            observe_trace = getattr(slot.provider, "ingress_trace", None) if slot else None
            if observe_trace is not None:
                timeline = observe_trace(event, arrived)
            refresh_access = getattr(slot.provider, "refresh_native_access", None) if slot else None
            if refresh_access is not None and runtime.accepts(message):
                friend = await refresh_access(event, message, runtime.identities)
                if message.conversation.kind is ChatKind.PRIVATE and friend is not True:
                    if friend is False:
                        await self._qq_friend_notice(runtime, event, message)
                    else:
                        event.set_extra("_ffa_inbox_retry", True)
                    event.stop_event()
                    return None
            if await self._identity_command(runtime, message, event):
                return None
            if await self._group_whitelist_command(runtime, message, event):
                return None
            if runtime.accepts(message):
                provider = runtime.connections[message.conversation.provider].provider
                cache_voice = getattr(provider, "cache_unmentioned_voice", None)
                if cache_voice and cache_voice(event, message):
                    await self._observe_new_account(runtime, message)
                    room = message.conversation
                    if (runtime.permissions.conversation(message.sender, room)
                            and runtime.seen.begin_delivery("ingress", message.event_id)):
                        try:
                            provider.observe(room, event.unified_msg_origin)
                            if provider.track_inbound(event, message):
                                stamp = runtime.identities.room_membership_signature(room)
                                if runtime.permissions.conversation(message.sender, room):
                                    self.group_media.observe(event, stamp, room=room.storage_key, mentioned=False)
                        except BaseException:
                            runtime.finish_receive(message, "retryable")
                            raise
                        runtime.finish_receive(message, "completed")
                    event.stop_event()
                    if timeline is not None:
                        timeline.category = "voice"
                        timeline.log()
                    return None
            room = message.conversation
            group_context = (
                room.kind is ChatKind.GROUP and room.bot not in message.mentions
                and item is not None and not message.media
            )
            admission_options = {"group_context": True} if group_context else {}
            admission = await runtime.admit_async(message, **admission_options)
            if admission is None and await self._observe_new_account(runtime, message):
                admission = await runtime.admit_async(message, **admission_options)
            if admission is not None:
                slot = runtime.connections[message.conversation.provider]
                observe = getattr(slot.provider, "observe", None)
                if observe is not None:
                    observe(message.conversation, event.unified_msg_origin)
                track = getattr(slot.provider, "track_inbound", None)
                if track is not None and not await asyncio.to_thread(track, event, message):
                    await runtime.finish_receive_async(message, "completed")
                    admission = None
            if admission is not None and group_context and admission.mode == "mention":
                await self._participate(message, admission, event, context_only=True)
                await runtime.finish_receive_async(message, "completed")
                event.stop_event()
                if timeline is not None:
                    timeline.log()
                return None
        except (AttributeError, KeyError, OSError, TypeError, ValueError, sqlite3.Error):
            event.set_extra("_ffa_inbox_retry", True)
            if admission is not None:
                await runtime.finish_receive_async(message, "retryable")
            admission = None
        except asyncio.CancelledError:
            if admission is not None:
                await runtime.finish_receive_async(message, "retryable")
            raise
        if admission is None:
            event.stop_event()
            if timeline is not None:
                timeline.log()
            return None
        if timeline is not None:
            timeline.mark("T3")

        event.set_extra("_ffa_message_event", message)
        event.set_extra("_ffa_reply_is_command", message.text.lstrip().startswith("/"))
        event.set_extra("_ffa_latest_arrival", arrived)
        event.set_extra("_ffa_platform_admission", admission)
        slot = runtime.connections[message.conversation.provider]
        is_material = getattr(slot.provider, "is_external_material", None)
        if is_material and is_material(event):
            event.set_extra("_ffa_material", True)
            self.chat_turns.resolve(item)
            item = None
        if timeline is not None:
            if message.text.lstrip().startswith("/"):
                timeline.category = "B"
            elif message.reply_to or event.get_extra("_ffa_material"):
                timeline.category = "F"
        receipt_key = admission.principal_id, message.conversation.storage_key
        pending = self.pending.peek((admission.principal_id, message.sender.storage_key),
                                    message.conversation.storage_key)
        if message.text.strip().lower() in {"/confirm", "/cancel"}:
            event.set_extra("_ffa_confirmation_captured", True)
            event.set_extra("_ffa_confirmation_at_arrival", pending)
        original_send = event.send
        original_stream = getattr(event, "send_streaming", None)
        recalled_inputs = getattr(slot.provider, "recalled_inputs", None)
        is_recalled = getattr(slot.provider, "is_recalled", None)
        source_message = message
        qq_card_scope = None
        previous_qq_read = None
        if message.conversation.kind is ChatKind.PRIVATE and message.conversation.provider.platform == "qq":
            qq_card_scope = (admission.principal_id, message.sender.storage_key, message.conversation.storage_key)
            qq_card_turn, previous_qq_read = self._qq_card_reads.begin(qq_card_scope)
            if previous_qq_read is not None:
                def previous_qq_read_allowed():
                    return (self._qq_card_reads.current(previous_qq_read)
                            and not (is_recalled and any(is_recalled(item) for item in previous_qq_read.inputs)))

                event.set_extra("_ffa_qq_previous_card_read", (previous_qq_read.url, previous_qq_read_allowed))
                event.set_extra("_ffa_qq_previous_read_retry_scope", previous_qq_read.retry_scope)

        def remember_delivered_qq_read():
            if qq_card_scope is None:
                return
            receipt = event.get_extra("_ffa_qq_card_read_receipt")
            if receipt is None:
                return
            event.set_extra("_ffa_qq_card_read_receipt", None)
            url, followed_previous, retry_scope = receipt
            inputs = tuple(item.message for item in turn.items) if turn else (source_message,)
            previous = previous_qq_read if followed_previous else None
            if not followed_previous or previous is not None and previous_qq_read_allowed():
                verifier = event.get_extra("_ffa_qq_card_followup_authorized") if not followed_previous else None
                self._qq_card_reads.remember(qq_card_scope, qq_card_turn, url, inputs, previous,
                                             source_allowed=verifier, retry_scope=retry_scope)

        publication_photo_candidate = None

        def remember_delivered_photo_observation(text):
            if (publication_photo_candidate and isinstance(text, str)
                    and event.get_extra("_ffa_publication_photo_observed")
                    and not (event.get_extra("_ffa_web_material") or event.get_extra("_ffa_reply_is_command"))):
                photo_scope, refs, inputs = publication_photo_candidate
                self._recent_publication_images.observe_delivery(photo_scope, refs, message.event_id, inputs, text)

        def source_recalled():
            if turn and recalled_inputs:
                return recalled_inputs(turn.items)
            return bool(is_recalled and is_recalled(source_message))

        def current_context():
            group_current = event.get_extra("_ffa_canonical_group_current")
            card_current = event.get_extra("_ffa_qq_card_followup_authorized")
            return (not source_recalled() and (group_current is None or group_current())
                    and (card_current is None or card_current()))

        transport = event.get_extra("_ffa_bili_transport_live")
        fenced_send = getattr(event, "fenced_send", None)

        def allowed():
            current = runtime.authorize(message)
            return (current is not None and current.principal_id == admission.principal_id
                    and current.role >= admission.role
                    and (not admission.room_moderator or current.room_moderator)
                    and current_context() and (transport is None or transport()))

        event.set_extra("_ffa_platform_authorize", allowed)
        event.set_extra("_ffa_source_recalled", source_recalled)
        filter_history = getattr(slot.provider, "filter_recalled_history", None)
        if filter_history is not None:
            def native_history(messages):
                inputs = [item.message for item in turn.items] if turn else (source_message,)
                return filter_history(source_message.conversation, inputs, messages)

            event.set_extra("_ffa_filter_recalled_history", native_history)

        tracks_history = getattr(slot.provider, "tracks_merged_history", None)
        if tracks_history is not None and source_message.conversation.kind is ChatKind.PRIVATE:
            def track_merged_history(current):
                return bool(turn and len(turn.items) > 1 and allowed() and
                            tracks_history(source_message.conversation, [item.message for item in turn.items], current))

            event.set_extra("_ffa_track_merged_history", track_merged_history)

        submitted = False
        completed = False
        sequence = 0
        turn = None
        schedule = None
        persona_result = None

        async def regenerate_without_memory():
            if (submitted or event.get_extra("_ffa_memory_regenerated")
                    or event.get_extra("_ffa_reply_is_command")
                    or not await asyncio.to_thread(allowed)):
                raise Superseded("FFA reply authorization changed")
            event.set_extra("_ffa_memory_regenerated", True)
            notes = effective_notes(await asyncio.to_thread(self.chat_settings.read), admission.principal_id,
                                    "" if message.conversation.kind is ChatKind.PRIVATE
                                    else message.conversation.storage_key)
            platform = message.conversation.provider.platform
            reply = await render(
                self.context, event.unified_msg_origin, "aiocqhttp" if platform == "qq" else platform,
                {"当前消息": message.text}, notes=notes,
                instructions="只回答当前消息。没有可靠资料的部分请如实说明，不能猜测以前发生的事。",
            )
            if not await asyncio.to_thread(allowed):
                raise Superseded("FFA reply authorization changed during regeneration")
            return reply or "这次可用的记忆发生了变化，我暂时无法确认相关细节。"

        async def ready_to_submit():
            await turn.ready()
            if recalled_inputs:
                if await asyncio.to_thread(recalled_inputs, turn.items):
                    raise Superseded("FFA reply source was recalled")
                await turn.ready()

        async def before_reply():
            if schedule is not None:
                if timeline is not None:
                    timeline.mark("pace_start")
                await schedule.wait()
                if timeline is not None:
                    timeline.mark("pace_end")
        async def before_stream_reply():
            await before_reply()
            if turn is not None:
                await ready_to_submit()

        event.set_extra("_ffa_wait_reply", before_stream_reply)

        async def checked_send(result):
            nonlocal sequence
            if event.get_extra("_ffa_unverified_native_reply"):
                return None
            progress = getattr(result, "type", None) == WEB_PROGRESS_TYPE
            receipt = result is event.get_extra("_ffa_management_receipt_result")
            persona = persona_result is not None and result is persona_result
            if event.get_extra("_ffa_persona_denied") and not receipt:
                return None
            if event.get_extra("_ffa_management_done") and not (progress or receipt or persona or event.get_extra("_ffa_web_material")):
                return None
            if event.get_extra("_ffa_reply_superseded", False) or event.get_extra("_ffa_memory_regenerated"):
                return None
            sequence += 1

            from fat_fish.integrations.deepseek_tool_output import clean_message, is_intermediate_message

            if not (receipt or progress or persona) and hasattr(result, "chain"):
                if is_intermediate_message(event, result):
                    native_result = event.get_result()
                    result_type = getattr(native_result, "result_content_type", None)
                    if getattr(result_type, "name", None) != "GENERAL_RESULT":
                        return None
                    result = event.plain_result("这次回复没有生成成功，请稍后再试。")
                if clean_message(result) and not result.chain:
                    return None

            paced = not (progress or receipt or persona)

            async def ready_for_reply():
                if paced:
                    await before_reply()
                if turn is not None:
                    await ready_to_submit()
                if event.get_extra("_ffa_reply_superseded", False) or not current_context():
                    raise Superseded("FFA reply source or memory authorization changed")

            async def send(authorize_native):
                nonlocal submitted, result
                if not current_context():
                    logger.info("FFA reply blocked before native send: source changed (event=%s)", source_message.event_id)
                    raise Superseded("FFA reply source or memory authorization changed")
                if not await self.memory_bridge.reply_valid(event):
                    logger.info("FFA reply blocked before native send: memory evidence unavailable (event=%s)",
                                source_message.event_id)
                    result = event.plain_result(await regenerate_without_memory())
                extra_authorize = event.get_extra("_ffa_management_receipt_authorized") if receipt else None
                if extra_authorize is not None and not await extra_authorize():
                    raise NotSubmitted("Recommendation authorization changed")
                async def fence(*, preflight=False):
                    nonlocal submitted
                    if (not await asyncio.to_thread(allowed) or not await self.memory_bridge.reply_valid(event)
                            or (extra_authorize is not None and not await extra_authorize())):
                        return False
                    try:
                        authorize_native(not preflight)
                    except asyncio.CancelledError:
                        return False
                    if not preflight:
                        submitted = True
                    return True

                native_reply = getattr(slot.provider, "reply_native", None)
                try:
                    if fenced_send is not None:
                        await ready_for_reply()
                        response = await fenced_send(result, fence)
                    else:
                        submitted = True
                        response = (await native_reply(event, message.conversation, result, original_send)
                                    if native_reply else await original_send(result))
                except (Exception, asyncio.CancelledError) as exc:
                    logger.warning("FFA native reply failed (event=%s, error=%s)",
                                   source_message.event_id, type(exc).__name__)
                    raise
                if response is not False:
                    event.set_extra("_ffa_native_reply_complete", time.monotonic())
                return response

            async def verify_fenced(receipt):
                try:
                    return await asyncio.to_thread(allowed) and await event.verify_fenced_reply(receipt)
                except (OSError, ValueError):
                    return False

            async def after_submit(response):
                delivered = response is not False if fenced_send is None else bool(getattr(response, "verified", False))
                if fenced_send is not None and not delivered:
                    event.set_extra("_ffa_unverified_native_reply", True)
                if receipt:
                    event.set_extra("_ffa_management_receipt_acked", delivered)
                text = result.get_plain_text() if hasattr(result, "get_plain_text") else result
                if (delivered and not receipt and isinstance(text, str) and text.startswith("【系统】")
                        and event.get_extra("_ffa_reply_is_command")):
                    words = message.text.strip().split()
                    if words:
                        page = event.get_extra("_ffa_bili_replayed_page")
                        if page is not None:
                            event.set_extra("_ffa_bili_replayed_page", None)
                            self._remember_bili_page(message, admission.principal_id, page["id"], page)
                        self._record_command(receipt_key, words, text.removeprefix("【系统】"))
                if delivered and not (receipt or progress):
                    if not persona:
                        remember_delivered_qq_read()
                        remember_delivered_photo_observation(text)
                    await self.memory_bridge.sent(event, result)
                    if event.get_extra("_ffa_original_input") is None:
                        self._record_group_reply(message, admission, event,
                                                 result.get_plain_text() if hasattr(result, "get_plain_text") else "")
            try:
                return await runtime.reply(message, admission, sequence, send,
                                           ready=ready_for_reply,
                                           commit=turn.commit if turn else None,
                                           after_submit=after_submit, check_on_submit=fenced_send is not None,
                                           verify_receipt=verify_fenced if fenced_send is not None else None,
                                           persistent=fenced_send is not None or
                                           getattr(slot.provider, "native_platform", None) == "aiocqhttp")
            except OSError:
                if fenced_send is None:
                    raise
                # The transport ledger already records the failure. Keep private text
                # out of the upstream response stage's error log.
                event.set_extra("_ffa_unverified_native_reply", True)
                return False

        async def checked_stream(generator, *args, **kwargs):
            nonlocal sequence
            sequence += 1

            async def send(authorize):
                streamed = False
                preview = ""
                guard = getattr(slot.provider, "guard_stream", None)

                def check_submission(mark_submitted=True):
                    nonlocal submitted, streamed
                    if not current_context():
                        raise Superseded("FFA stream source changed")
                    authorize(mark_submitted)
                    if mark_submitted:
                        submitted = streamed = True

                async def guarded():
                    nonlocal preview
                    async for part in generator:
                        if (event.get_extra("_ffa_persona_denied") or
                                event.get_extra("_ffa_management_done") and not event.get_extra("_ffa_web_material")):
                            continue
                        if not guard and not streamed:
                            await before_stream_reply()
                        if not await self.memory_bridge.reply_valid(event):
                            if streamed:
                                raise Superseded("FFA stream memory authorization changed")
                            replacement = await regenerate_without_memory()
                            check_submission(not guard)
                            preview = replacement
                            yield replacement if isinstance(part, str) else event.plain_result(replacement)
                            return
                        check_submission(not guard)
                        text = part if isinstance(part, str) else (
                            part.get_plain_text() if hasattr(part, "get_plain_text") else "")
                        if timeline is not None and text.strip():
                            timeline.mark("T7")
                        if len(preview) < 1500:
                            preview += text[:1500 - len(preview)]
                        yield part

                with guard(event, check_submission) if guard else nullcontext():
                    result = await original_stream(guarded(), *args, **kwargs)
                if streamed and result is not False:
                    event.set_extra("_ffa_native_reply_complete", time.monotonic())
                    remember_delivered_qq_read()
                    remember_delivered_photo_observation(preview)
                    await self.memory_bridge.sent(event, streamed_text=preview)
                    if event.get_extra("_ffa_original_input") is None:
                        self._record_group_reply(message, admission, event, preview)
                return result

            return await runtime.reply(message, admission, sequence, send, check_on_submit=True,
                                       commit=turn.commit if turn else None)

        event.send = checked_send
        if original_stream is not None:
            event.send_streaming = checked_stream
        try:
            if not await asyncio.to_thread(allowed):
                event.stop_event()
                completed = True
                return None
            window = getattr(slot.provider, "reply_window", DEFAULT_REPLY_WINDOW)
            if item is not None:
                turn = self.chat_turns.admit(item, admission.principal_id, reply_window=window)
                event.set_extra("_ffa_chat_turn", turn)
                event.set_extra("_ffa_latest_arrival", turn.items[-1].arrived)
            if getattr(self.context, "get_registered_star", None) and not event.get_extra("_ffa_reply_is_command"):
                schedule = turn.schedule if turn else ReplySchedule(arrived, window=window)
            if turn is not None and len(turn.items) > 1:
                from astrbot.api.message_components import Plain

                merged = "\n".join(part.message.text.strip() for part in turn.items)
                mentions = tuple(dict.fromkeys(mention for part in turn.items for mention in part.message.mentions))
                event.set_extra("_ffa_original_input", message)
                media = tuple(media for source in turn.items for media in source.message.media)
                message = replace(message, text=merged, mentions=mentions, media=media)
                event.message_str = event.message_obj.message_str = merged
                parts = event.get_messages()
                seen_mentions = set()
                merged_parts = [Plain(merged)]
                for source in turn.items:
                    for part in source.parts:
                        kind = type(part).__name__
                        if kind == "At":
                            if part.qq in seen_mentions:
                                continue
                            seen_mentions.add(part.qq)
                        if kind != "Plain":
                            merged_parts.append(part)
                parts[:] = merged_parts
                if message.conversation.provider.platform == "qq":
                    segments = []
                    for source in turn.items:
                        raw = getattr(source.native.message_obj, "raw_message", None)
                        if isinstance(raw, dict) and isinstance(raw.get("message"), list):
                            segments.extend(raw["message"])
                    event.set_extra("_ffa_merged_onebot_segments", segments)
                event.set_extra("_ffa_message_event", message)
            if turn is not None and message.media:
                # Keep file/image captions together before starting the expensive reader.
                delay = min(turn.limit, turn.items[-1].arrived + 2.5) - asyncio.get_running_loop().time()
                if delay > 0:
                    await asyncio.sleep(delay)
            if timeline is not None:
                timeline.mark("T4")
            private = message.conversation.kind is ChatKind.PRIVATE
            if turn is not None and len(turn.items) > 1 and not await asyncio.to_thread(allowed):
                event.stop_event()
                completed = True
                return None
            if message.quoted_sender:
                author = Account(message.conversation.provider, message.quoted_sender)
                if (runtime.identities.resolve_principal(author)[1] == Role.BLOCKED
                        or runtime.identities.is_room_blocked(message.conversation, author)):
                    event.stop_event()
                    completed = True
                    return None
            words = message.text.strip().split()
            media = getattr(slot.provider, "prepare_media", None)
            from fat_fish.gateway.pending_publication_intent import PENDING_PUBLICATION_ACTIONS
            from fat_fish.gateway.publication_request import (
                PublicationIntent, bili_publication_context, classify_natural_publication, publication_candidate,
            )

            request = explicit_publication_revision(message.text)
            publication_followup = None
            image_source = "current"
            content_source = "none"
            prepared_publication_quote = False

            def author_allowed(subject):
                if subject == message.conversation.bot:
                    return True
                try:
                    account = Account(message.conversation.provider, subject)
                except ValueError:
                    return False
                return (runtime.identities.resolve_principal(account)[1] != Role.BLOCKED
                        and not runtime.identities.is_room_blocked(message.conversation, account))

            if private and admission.role == Role.OWNER:
                if message.conversation.provider.platform in {"qq", "lark"}:
                    self._desktop_bili_owner_message = replace(message, text="", media=())
                from fat_fish.gateway.bili_search_intent import classify_new_bili_search, is_new_bili_search_candidate

                actor = (admission.principal_id, message.sender.storage_key)
                candidate = publication_candidate(message.text) and not event.get_extra("_ffa_material")
                if message.reply_to and media is not None and (candidate or pending) and not message.text.lstrip().startswith("/"):
                    from fat_fish.gateway.publication_image import native_publication_images

                    event.set_extra("_ffa_publication_current_images", native_publication_images(event))
                    try:
                        await media(event, message, allowed, author_allowed)
                        prepared_publication_quote = True
                    except (UnsupportedMedia, OSError, LookupError):
                        prepared_publication_quote = False
                    except (ValueError, PermissionError):
                        event.stop_event()
                        completed = True
                        return None
                if request is None:
                    publication_followup = await self._publication_followup(slot, message, event, actor, pending, allowed)
                if publication_followup is None and candidate and request is None:
                    chat, receipts, quote_material = await self._publication_intent_context(slot, message, event, actor)
                    if await asyncio.to_thread(allowed):
                        publication_followup = await classify_natural_publication(
                            self.context, event.unified_msg_origin, message.text.strip(), chat=chat, receipts=receipts,
                            quote=quote_material, images=len(message.media),
                            recent_images=await asyncio.to_thread(self._recent_publication_images.count,
                                                                  (actor, message.conversation.storage_key)),
                        )
                        if self.pending.peek(actor, message.conversation.storage_key) != pending:
                            publication_followup = "changed"
                if isinstance(publication_followup, PublicationIntent):
                    decision = publication_followup
                    publication_followup = decision.action
                    image_source, content_source = decision.images, decision.source
                if publication_followup == "chat":
                    publication_followup = None
                if publication_followup in {"confirm", "cancel"}:
                    request = None
                    words = ["/" + publication_followup]
                    event.set_extra("_ffa_confirmation_captured", True)
                    event.set_extra("_ffa_confirmation_at_arrival", pending)
                    event.set_extra("_ffa_reply_is_command", True)
                elif publication_followup in {"draft", "edit"}:
                    action = publication_followup
                    if action == "draft" and not bili_publication_context(message.text):
                        action = "draft_platform_context"
                    request = (action, message.text.strip())
                elif publication_followup in {"clarify", "changed", "unverified_quote"}:
                    event.stop_event()
                    event.set_extra("_ffa_reply_is_command", True)
                    if pending and pending[1] == "bili-dynamic-revision":
                        clarification = "你是要删除刚才预览中的动态吗？也可以发送 /cancel 取消。"
                    elif pending and pending[1] in {"bili-dynamic", "bili-dynamic-preparing"}:
                        clarification = "你是要直接发布刚才这版，还是要改稿？也可以发送 /cancel 取消。"
                    else:
                        clarification = "你是想起草一条 B 站动态吗？如果要配图，请说明用哪张，或直接引用图片。"
                    receipt = {
                        "clarify": clarification,
                        "changed": "预览已变化或过期，请重新发起该操作。",
                        "unverified_quote": "这条引用无法核对为当前预览。请在原私聊查看当前预览，再决定如何处理。",
                    }[publication_followup]
                    if await asyncio.to_thread(allowed):
                        await self._send_command_receipt(event, None, receipt)
                    completed = True
                    return None
                editable = self._editable_bili_word_previews.get((actor, message.conversation.storage_key))
                if editable and editable[0] > time.monotonic() and not message.reply_to:
                    from fat_fish.gateway.publication_attachment import is_returned_word_preview

                    if is_returned_word_preview(event.get_messages(), message.text,
                                                projects_filename=message.conversation.provider.platform == "lark"):
                        words = ["/bili", "publish", "import"]

                if publication_followup is None and request is None:
                    expected = await self._natural_bili_page(runtime, message, admission.principal_id, event)
                    if expected is not None:
                        event.set_extra("_ffa_bili_expected_page", expected)
                        event.set_extra("_ffa_reply_is_command", True)
                        words = ["/bili", "results", "next"]
                    elif (not message.media and not message.reply_to
                          and is_new_bili_search_candidate(message.text.strip())
                          and await asyncio.to_thread(allowed)):
                        chat = await self._bili_search_intent_chat(slot, message, event)
                        if query := await classify_new_bili_search(
                                self.context, event.unified_msg_origin, message.text.strip(), chat=chat,
                        ):
                            words = ["/bili", "search", query]

            if (private and admission.role == Role.OWNER and message.conversation.provider.platform in {"qq", "lark"}
                    and message.media and all(part.kind == "image" for part in message.media)
                    and not event.get_extra("_ffa_material") and not message.reply_to
                    and await asyncio.to_thread(allowed)):
                from fat_fish.gateway.publication_image import native_publication_images

                refs = native_publication_images(event)
                if len(refs) == len(message.media):
                    actor = (admission.principal_id, message.sender.storage_key)
                    photo_scope = (actor, message.conversation.storage_key)
                    source_inputs = tuple(item.message for item in turn.items) if turn else (source_message,)
                    platform = message.conversation.provider.platform
                    source_guard = None
                    if platform == "lark":
                        visible = getattr(slot.provider, "publication_image_visible", None)
                        native_chat = getattr(getattr(event.message_obj, "raw_message", None), "chat_id", None)
                        source_id = message.message_id
                        if callable(visible):
                            source_guard = lambda: visible(native_chat, source_id)
                        else:
                            source_guard = lambda: False
                        source_inputs = tuple(replace(item, media=()) for item in source_inputs)
                    self._recent_publication_images.remember(photo_scope, message.event_id, refs, source_inputs,
                                                            platform=platform, source_allowed=source_guard)
                    publication_photo_candidate = (photo_scope, refs, source_inputs)
                    event.set_extra("_ffa_publication_photo_count", len(refs))
            if request is not None and private:
                event.stop_event()
                try:
                    token = event.get_extra("_ffa_inbox_token")
                    if token is not None:
                        await asyncio.to_thread(self._onebot_inbox.mark_mutation, *token)
                    if message.reply_to and media is not None and admission.role == Role.OWNER:
                        from fat_fish.gateway.publication_image import native_publication_images

                        if not prepared_publication_quote:
                            event.set_extra("_ffa_publication_current_images", native_publication_images(event))
                            await media(event, message, allowed, author_allowed)
                        if await asyncio.to_thread(allowed):
                            self._remember_bili_quote(event, message, admission)
                    if request[0] == "edit" and (not pending or pending[1] != "bili-dynamic"):
                        receipt = "当前没有可修改的动态预览。请重新提出发布要求。"
                    else:
                        receipt = await self._natural_bili_publication(
                            runtime, message, admission, event, request, allowed, expected_pending=pending,
                            image_source=image_source, content_source=content_source,
                        )
                except (OSError, PermissionError, sqlite3.Error, TypeError, ValueError) as exc:
                    logger.warning("FFA publication preview unavailable (%s)", type(exc).__name__)
                    receipt = "本次未能生成完整预览，未发送动态。"
                if receipt and await asyncio.to_thread(allowed):
                    await self._send_command_receipt(event, None, receipt)
                completed = True
                return None
            explicit_reminder = ()
            if words and words[0].lower() in {"/remind", "/reminder"} and words[1:2] in (["add"], ["addto"]):
                prefix_size = 3 if words[1] == "addto" else 2
                if len(words) <= prefix_size:
                    event.stop_event()
                    await event.send(event.plain_result("【系统】请提供提醒的时间和事项。"))
                    completed = True
                    return None
                explicit_reminder = (words[1] + "-exact", *words[2:prefix_size])
                event.set_extra("_ffa_canonical_wake", True)
                event.is_wake = True
                event.is_at_or_wake_command = True
            if words and words[0].startswith("/") and not explicit_reminder:
                name = words[0][1:].lower()
                if self.commands.find(name) is not None or words[1:] == ["help"]:
                    event.stop_event()
                    command = Command(name, tuple(words[1:]))
                    receipt = await self._dispatch_command(runtime, message, admission, command, event, allowed)
                    if receipt:
                        await self._send_command_receipt(event, command, receipt)
                    completed = True
                    return None
            if timeline is not None:
                timeline.mark("memory_start")
            try:
                if timeline is not None:
                    timeline.mark("media_start")
                if media is not None:
                    if not prepared_publication_quote:
                        await media(event, message, allowed, author_allowed)
                    if private and message.reply_to and admission.role == Role.OWNER and await asyncio.to_thread(allowed):
                        self._remember_bili_quote(event, message, admission)
                if private:
                    await self.group_media.transcribe(event, None, self.context, allowed,
                                                     room=message.conversation.storage_key)
                if not private:
                    room = message.conversation.storage_key
                    epoch = await asyncio.to_thread(runtime.identities.room_membership_signature, message.conversation)
                    def media_allowed():
                        return allowed() and runtime.identities.room_membership_signature(message.conversation) == epoch

                    if not await asyncio.to_thread(media_allowed):
                        raise PermissionError("Group media authorization changed")
                    self.group_media.observe(event, epoch, room=room,
                                             mentioned=message.conversation.bot in message.mentions)
                    await self.group_media.transcribe(event, epoch, self.context, media_allowed, room=room)
                    if not await asyncio.to_thread(media_allowed):
                        raise PermissionError("Group media authorization changed")
                if any(type(part).__name__ == "Record" for part in event.get_messages()):
                    raise UnsupportedMedia(VOICE_UNAVAILABLE)
                if message.media or event.get_messages():
                    await prepare_media(event, allowed, forward_reader=getattr(self, "forward_reader", None),
                                        author_allowed=author_allowed,
                                        resolve_forward=getattr(slot.provider, "resolve_forward", None))
            except UnsupportedMedia as exc:
                event.stop_event()
                if await asyncio.to_thread(allowed):
                    await event.send(event.plain_result(str(exc)))
                completed = True
                return None
            except (ValueError, PermissionError):
                event.stop_event()
                completed = True
                return None
            finally:
                if timeline is not None:
                    timeline.mark("media_end")
            if timeline is not None:
                timeline.mark("memory_end")
            if not await asyncio.to_thread(allowed) or not await self._participate(message, admission, event):
                event.stop_event()
                completed = True
                return None
            if message.conversation.kind is ChatKind.GROUP:
                roster = getattr(slot.provider, "group_members", None)
                if roster:
                    members = await roster(event, message)
                    if members and await asyncio.to_thread(allowed):
                        event.set_extra("_ffa_group_native_roles", json.dumps([
                            {"发言者": self.participation.label(message.conversation.storage_key, current.principal_id),
                             "昵称": member["name"], "平台群身份": member["role"]}
                            for subject, member in members.items()
                            if member["role"] in {"owner", "admin"}
                            and (current := runtime.permissions.conversation(
                                Account(message.conversation.provider, subject), message.conversation))
                        ], ensure_ascii=False))
            if not await asyncio.to_thread(allowed):
                event.stop_event()
                completed = True
                return None
            await asyncio.to_thread(self.chat_settings.prepare, event, message, admission)
            event.set_extra("_ffa_recent_command_receipts", self._followup_receipts(receipt_key, message.text))
            event.set_extra("_ffa_timed_program_receipts", self._followup_receipts(receipt_key, message.text, timed=True))
            event.set_extra("_ffa_command_intent_receipts", tuple(self._recent_commands(receipt_key)[-2:]))
            management_pending = None if pending and pending[1] in PENDING_PUBLICATION_ACTIONS else pending
            self._bind_management(runtime, message, admission, event, allowed, explicit_reminder, management_pending)
            if qq_card_scope is not None:
                native_inputs = tuple(item.native for item in turn.items) if turn else (event,)
                event.set_extra("_ffa_qq_card_links", tuple(dict.fromkeys(
                    link for native in native_inputs if (link := native.get_extra("_ffa_qq_bili_card_link")))))
            if private and admission.role == Role.OWNER:
                event.set_extra("_ffa_remember_bili_source", lambda url: self._remember_bili_source(
                    message, admission.principal_id, url))
                if self._external_reads is not None and (bot := os.getenv("FFA_BILI_BOT_UID")):
                    event.set_extra("_ffa_record_bili_read", lambda url: asyncio.to_thread(
                        self._external_reads.store.remember_exploration_read, bot, admission.principal_id, url,
                    ))
                event.set_extra("_ffa_enqueue_bili_chat_media", lambda evidence, mode, verify, **options:
                    self._enqueue_bili_chat_media(runtime, message, admission.principal_id, evidence, mode, verify, **options))
            try:
                await upload_attachments(event, self.context, allowed)
            except UnsupportedMedia as exc:
                event.stop_event()
                if await asyncio.to_thread(allowed):
                    await event.send(event.plain_result(str(exc)))
                completed = True
                return None
            except PermissionError:
                event.stop_event()
                completed = True
                return None
            if timeline is not None:
                timeline.mark("ready")
            if private:
                memory_source = await self.memory_bridge.source_lookup(event, message, admission, allowed)
                if memory_source is not None:
                    event.set_extra("_ffa_reply_is_command", True)
                    if await asyncio.to_thread(allowed):
                        await self._send_command_receipt(event, None, memory_source, management=True)
                    event.stop_event()
                    completed = True
                    return None
            result = await downstream()
            management = event.get_extra("_ffa_management_turn")
            if (event.get_extra("_ffa_management_followup") and event.get_extra("_ffa_agent_finished")
                    and not event.get_extra("_ffa_web_material") and await asyncio.to_thread(allowed)):
                config = await asyncio.to_thread(self.chat_settings.read)
                notes = effective_notes(config, admission.principal_id, "" if private else message.conversation.storage_key)
                reply = management_reply(
                    event.get_extra("_ffa_management_persona_text"), notes=notes,
                    previous_notes=event.get_extra("_ffa_persona_notes", ""),
                )
                for segment in reply_segments(reply):
                    persona_result = event.plain_result(segment)
                    await checked_send(persona_result)
            elif not submitted and management is not None and management.feedback and await asyncio.to_thread(allowed):
                await self._send_command_receipt(event, None, management.feedback, management=True)
            completed = True
            return result
        except (ConnectionError, TimeoutError):
            slot.state = "unhealthy"
            event.stop_event()
            return None
        except asyncio.CancelledError as exc:
            event.stop_event()
            if isinstance(exc, Superseded) or turn is not None and turn.superseded:
                completed = True
                return None
            raise
        finally:
            await release_attachments(event)
            if turn is not None:
                self.chat_turns.finish(turn)
            event.set_extra("_ffa_platform_authorize", None)
            event.set_extra("_ffa_management_turn", None)
            event.set_extra("_ffa_chat_turn", None)
            event.send = original_send
            if original_stream is not None:
                event.send_streaming = original_stream
            state = ("completed" if completed else "unknown"
                     if submitted or event.get_extra("_ffa_mutating_tool_started") else "retryable")
            await runtime.finish_receive_async(message, state)
            event.set_extra("_ffa_inbox_retry", state == "retryable")
            if timeline is not None:
                timeline.log()
