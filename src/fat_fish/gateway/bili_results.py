"""Bilibili result presentation shared by commands and background replies."""
import logging
import re

from fat_fish.external_platform.bili_plain_text import bili_plain_text
from fat_fish.memory.experience import sensitive_information


logger = logging.getLogger(__name__)



def format_bili_discovery(snapshot):
    from fat_fish.external_platform.bili_search import (
        format_search_result, format_video_candidates, search_failure_message,
    )

    result = snapshot["result"]
    if snapshot.get("purpose") == "exploration":
        return format_bili_task_status(snapshot)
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


def format_bili_task_status(snapshot):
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
        return format_bili_discovery({**snapshot, "purpose": None})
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
        if result.get("recommendation_skipped") == "expired":
            lines.append("推荐计划已到期，本次未推送。可发送 /bili recommend status 查看。")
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
