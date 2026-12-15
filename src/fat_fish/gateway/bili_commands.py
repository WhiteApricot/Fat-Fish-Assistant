"""Authenticated Bilibili commands and their policy dispatch."""
import asyncio
import json
import logging
import os
import re
from pathlib import Path
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fat_fish.external_platform.authorization_expiry import format_expiry
from fat_fish.communication.model import ChatKind, NotSubmitted
from fat_fish.core.identity import Role
from fat_fish.external_platform.bili_plain_text import bili_plain_text
from fat_fish.memory.experience import contains_secret
from fat_fish.commands.bili_help import bili_help
from fat_fish.commands.bili_schedule import delivery_channel, expand_schedule


from fat_fish.gateway.management_event import _ManagementEvent, settings_reply
logger = logging.getLogger(__name__)







async def bili_command(self, runtime, message, admission, words, event):
    args = tuple(words[1:])
    if args == ("help",) or len(args) == 2 and args[1] == "help":
        return bili_help(message.conversation.kind is ChatKind.PRIVATE, admission.role == Role.OWNER,
                         args[0] if len(args) == 2 else None)
    if args == ("login-status",):
        from fat_fish.external_platform.bili_search import login_status

        if message.conversation.kind is not ChatKind.PRIVATE or admission.role != Role.OWNER:
            return "只有主人可以在已认证的私聊核实 B 站登录状态。"

        def authorize():
            current = runtime.authorize(message)
            return current is not None and current.role == Role.OWNER and current.principal_id == admission.principal_id

        return await login_status(authorize)
    if os.getenv("FFA_BILI_RUNTIME_DISABLED") == "1":
        return settings_reply(event, "Bilibili 未启动。可在 DeepSeek Harness 的「聊天」设置启动。",
                               code="platform_offline")

    from fat_fish.external_platform.interaction_settings import InteractionSettings
    from fat_fish.external_platform.policy import Admission as ExternalAdmission

    if message.conversation.kind is not ChatKind.PRIVATE:
        return settings_reply(event, "请在已认证的私聊中输入 /bili 指令。", code="not_authorized")
    natural = isinstance(event, _ManagementEvent)
    if natural:
        from fat_fish.commands.bili_queries import query_issue

        if admission.role != Role.OWNER:
            return "只有主人可以在已认证的私聊查询 B 站状态。"
        if issue := query_issue(args, event.original_text):
            return issue
        current = await asyncio.to_thread(runtime.authorize, message)
        if current is None or current.role != Role.OWNER or current.principal_id != admission.principal_id:
            return "当前私聊授权已变化，未执行 B 站查询。"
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
            return settings_reply(event, "推荐设置未保存。\n" + bili_help(True, True, "recommend"))
        if not plan:
            return settings_reply(event, "主动推荐已关闭。", applied=options == ("off",))
        config = plan["config"]
        if config["expires"] <= tasks.store.clock():
            return "主动推荐授权已过期。"
        expires = format_expiry(config["expires"], ZoneInfo(config["timezone"]))
        if options != ("status",):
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
        return settings_reply(event, status, applied=options[:1] in {("on",), ("at",)})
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
                return settings_reply(event, "每日推荐还没开启。" + reason,
                                       code="invalid_recommendation_policy")
            return "每日推荐设置未能处理。"
        if options:
            tasks.scheduler.notify()
        return settings_reply(event, "每日推荐已开启。读完符合条件的视频后，会按所选渠道尝试送达。"
                               if enabled else "每日推荐已关闭。", applied=bool(options))
    if args[:1] == ("schedule",):
        tasks = self._start_external_reads()
        owner_exploration = args[1:2] == ("owner",)
        options = args[2:] if owner_exploration else args[1:]
        label = "主人兴趣探索" if owner_exploration else "肥鱼助手自主探索"
        if options[:1] == ("on",) and not tasks.exploration_configured:
            return settings_reply(event, "DeepSeek Harness 的阅读功能尚未就绪，暂时无法开启探索。",
                                   code="reading_not_ready")
        try:
            options = expand_schedule("schedule", options, tasks.store.clock())
            kwargs = {"kind": "owner"} if owner_exploration else {}
            plan = await asyncio.to_thread(tasks.configure_schedule, message, admission.principal_id, options,
                                           **kwargs)
        except (ValueError, PermissionError, ZoneInfoNotFoundError, OverflowError):
            return settings_reply(event, "探索计划未保存。\n" + bili_help(True, True, "schedule"))
        if options[:1] in {("on",), ("off",)}:
            tasks.scheduler.notify()
        if not plan or not plan["enabled"]:
            return settings_reply(event, f"{label}已关闭。", applied=options == ("off",))
        if not tasks.exploration_configured:
            return "探索计划已保存。DeepSeek Harness 的阅读功能就绪后才能开始探索。"
        config = plan["config"]
        return settings_reply(event, f"{label}每日 {config['starts']}–{config['stops']} "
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
        if auto:
            return "已安排 B 站搜索，候选结果会发回当前私聊。" if natural else None
        return "已安排 B 站搜索。可用 /bili results 查看结果。"
    if args in {("results",), ("results", "next"), ("results", "retry"), ("results", "cancel")}:
        tasks = self._start_external_reads()
        if args[-1] in {"next", "retry"}:
            origin = self._capture_discovery_origin(runtime, message)
            expected = event.get_extra("_ffa_bili_expected_page") if hasattr(event, "get_extra") else None
            retry = args[-1] == "retry" or expected is not None and event.get_extra("_ffa_bili_retry_search")
            if retry and expected is None:
                latest = await asyncio.to_thread(tasks.latest_discovery, message, admission.principal_id)
                if not latest or latest["state"] != "failed":
                    return "当前私聊没有可以重试的失败搜索。"
                expected = latest["id"]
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
                if natural:
                    return "已安排重试搜索，结果会发回当前私聊。" if retry else "正在查找下一页，结果会发回当前私聊。"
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
        if auto:
            return "正在查找相关视频，结果会发回当前私聊。" if natural else None
        return "正在查找相关视频。可用 /bili results 查看。"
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
        if auto:
            return "正在读取创作者的公开活动，结果会发回当前私聊。" if natural else None
        return "正在读取创作者的公开活动。可用 /bili results 查看。"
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


def share_bili_account(self, runtime, principal, bot):
    matches = []
    for address, slot in runtime.connections.copy().items():
        if address.platform == "bilibili" and slot.enabled and slot.provider.bot == bot:
            matches.extend(runtime.identities.accounts_for(principal, address))
    return matches[0] if len(matches) == 1 else None


def share_actor(self, runtime, message, principal):
    from fat_fish.external_platform.policy import Admission as ExternalAdmission

    current = runtime.authorize(message)
    owner = bool(current and current.principal_id == principal and current.role == Role.OWNER)
    return ExternalAdmission(authenticated=owner, owner=owner)


async def refresh_share_actor(self, runtime, message, principal):
    return await asyncio.to_thread(self._share_actor, runtime, message, principal)


async def dispatch_scheduled_bili_share(self, runtime, message, recipient, token, channel, *, authorize):
    admission = await asyncio.to_thread(runtime.authorize, message)
    if admission is None or admission.principal_id != recipient or not await asyncio.to_thread(authorize):
        return "not_submitted"
    result = await self._bili_share(runtime, message, admission, token, channel,
                                    scheduled=True, extra_authorize=authorize)
    if result in {"submitted", "unknown", "not_submitted"}:
        return result
    reason = result if isinstance(result, str) and not contains_secret(result) else "所选 B 站渠道不可用。"
    return "not_submitted", reason


async def bili_share(self, runtime, message, admission, token, selected, *, reconcile=False,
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


async def bili_recommend(self, runtime, message, admission, event):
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


def bili_interest_command(self, runtime, message, principal, args):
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


def save_bili_reply_policy(settings, args, *, authorize):
    stranger, *authors = args
    known = int(authors.pop(0).removeprefix("users=")) if authors and authors[0].startswith("users=") else None
    return settings.replies(stranger_limit=int(stranger), assistant_user_limit=known,
                            authors=authors, authorize=authorize)


async def bili_access_command(self, runtime, message, principal, args):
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


async def bili_video_interaction_command(self, runtime, message, admission, action, args):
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


async def bili_comment_command(self, runtime, message, admission, args, event, *, confirmed=False):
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
