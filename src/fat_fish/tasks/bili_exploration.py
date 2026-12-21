"""Bilibili exploration, durable read checkpoints, and summary preparation."""

import asyncio
from collections import deque
from hashlib import sha256
import json
import os

from fat_fish.communication.model import key
from fat_fish.external_platform.dsh_evidence import CandidateBatchChoice, CandidateChoice, permits_summary_evidence
from fat_fish.integrations import bilibili_read
from fat_fish.integrations.bili_evidence import matches_source, video_signature
from fat_fish.external_platform.dsh_sessions import SessionScope
from fat_fish.external_platform.bili_search import (
    discover_videos, search_videos,
    read_video_play_count,
)
from fat_fish.tasks.executor import ReadSlice
from fat_fish.tasks.store import (
    DEFAULT_EXPLORATION_VIDEOS,
    MAX_EXPLORATION_VIDEOS,
)


MIN_EXPLORATION_VIDEO_VIEWS = 300
PRIVATE_RECOMMENDATION_SUBTITLE_CHARS = 2200
PRIVATE_RECOMMENDATION_SUBTITLE_LINES = 36



async def explore_subtitle_parts(self, progress, authorize):
    from fat_fish.integrations.bili_chat_video import read_video_subtitle_part

    base = progress["base"]
    collected = progress["collected"]
    reference = bilibili_read.resolve(base["source"]["url"])
    if reference is None or reference.kind != "video":
        raise ValueError("Invalid subtitle source")
    parts = base["metadata"]["parts"]
    recorded = {row["number"]: row for row in collected}
    part = next((row for row in parts if row["number"] not in recorded), None)
    if part is not None:
        result = await read_video_subtitle_part(
            reference, part, account_reads=progress.get("account_reads", False),
            authorize=authorize, include_incomplete=True, extended=True,
        )
        if not await authorize():
            raise PermissionError("Exploration grant changed")
        evidence = {"number": part["number"], "cid": part["cid"],
                    "state": result["subtitle_read"], "authentication": result.get("authentication", "anonymous")}
        if result["subtitle_read"] == "complete":
            track = result["subtitles"]
            evidence.update(language=track["language"], start_seconds=track["coverage_start_seconds"],
                            end_seconds=track["coverage_end_seconds"], text=result["text"])
            if collected_at := track.get("collected_at"):
                evidence["collected_at"] = collected_at
        elif track := result.get("public_subtitles") or (
                result.get("subtitles") if evidence["authentication"] == "anonymous" else None):
            evidence["text"] = "\n".join(cue["text"] for cue in track["sample"][:12])[:700]
        if (evidence["state"] != "complete" and evidence["authentication"] == "verified_bot"
                and progress.get("account_reads") and isinstance(result.get("subtitles"), dict)):
            evidence["private_sample"] = "\n".join(
                cue["text"] for cue in result["subtitles"].get("sample", ())[:36]
            )[:2200]
        recorded[part["number"]] = evidence
        if evidence["state"] != "cooldown":
            return ReadSlice({"subtitle_parts_pending": {**progress, "collected": list(recorded.values())}},
                             resume_after=0)
    collected = [recorded.get(row["number"], {"number": row["number"], "cid": row["cid"],
                                              "state": "not_attempted"}) for row in parts]
    complete = [row for row in collected if row["state"] == "complete"]
    private = progress.get("account_reads") and any(
        row.get("authentication") == "verified_bot"
        and (row["state"] == "complete" or row.get("private_sample")) for row in collected
    )
    signature = video_signature(base)
    if part is None:
        current = json.loads(await bilibili_read.read_target(reference.url, public_only=True))
        if not await authorize():
            raise PermissionError("Exploration grant changed")
        if (current.get("source") != base["source"] or current.get("authentication") != "anonymous"
                or video_signature(current) != signature):
            return ReadSlice({"source": base["source"], "status": "unavailable",
                              "subtitle_read": "source_unverified"}, failed=True)
    resume = {"signature": signature, "collected": [
        row for row in complete if row.get("authentication") == "anonymous"
    ]}
    text = "\n".join(
        f'P{row["number"]}：\n{material}' for row in collected
        if (material := row.get("text") if row["state"] == "complete" else row.get("private_sample"))
    )
    projected = [{key: value for key, value in row.items() if key not in {"text", "private_sample"}}
                 for row in collected]
    document = {**base, "origin": "bot_exploration", "subtitle_parts": projected,
                "text": text, "subtitle_read": "incomplete"}
    if len(complete) == len(parts):
        document.update(status="complete", subtitle_read="complete",
                        authentication="verified_bot" if private else "anonymous",
                        reading_mode="account_subtitles" if private else "public_subtitles",
                        coverage=f"完成全部 {len(complete)} 个分 P 的字幕阅读。")
        return ReadSlice({"summary_evidence": document}, resume_after=0)
    document.update(status="partial", subtitle_resume=resume,
                    coverage="仅依据已取得的字幕，未读取的部分不作推断。")
    if private:
        document.update(authentication="verified_bot", reading_mode="account_subtitles")
    if part is not None:
        document["reason"] = "B 站暂时限制了读取。"
        if text:
            return ReadSlice({"summary_evidence": document}, resume_after=0)
        return ReadSlice(document)
    if private:
        return ReadSlice({"summary_evidence": document}, resume_after=0)
    if not text:
        document["text"] = "\n".join(row.get("text", "") for row in collected)[:900]
    return ReadSlice({"context_evidence": document}, resume_after=0)


async def explore_public_context(self, checkpoint, authorize, *, owner_interest=False, lease=None):
    from fat_fish.external_platform.bili_media import read_video_frames
    from fat_fish.integrations.bili_chat_video import focused_video_read
    from fat_fish.memory.experience import sensitive_information

    evidence = dict(checkpoint["context_evidence"])
    source = evidence.get("source", {})
    reference = bilibili_read.resolve(source.get("url") or "")
    metadata = evidence.get("metadata", {})
    if (reference is None or reference.kind != "video" or source.get("native_id") != reference.native_id
            or evidence.get("authentication") != "anonymous" or not metadata.get("aid")):
        return ReadSlice({"status": "unavailable", "reason": "exploration_evidence_unavailable"}, failed=True)

    for field in ("comments", "danmaku"):
        if field in evidence:
            continue
        snapshot = json.loads(await focused_video_read(
            reference.url, {field}, 1, account_reads=False, authorize=authorize, preloaded=evidence, expanded=True,
        ))
        if not await authorize():
            raise PermissionError("Exploration grant changed")
        sample = snapshot.get(field, {})
        if snapshot.get("read_throttled") or sample.get("status") == "blocked":
            return ReadSlice({"source": source, "status": "unavailable", "reason": "exploration_platform_restricted"},
                             failed=True)
        items = []
        seen = set()
        for row in sample.get("items", ()):
            text = row["text"].strip()
            if not text or text in seen or sensitive_information(text):
                continue
            seen.add(text)
            item = {"text": text[:95]}
            if field == "danmaku":
                item["time_seconds"] = row["time_seconds"]
            items.append(item)
        evidence[field] = {"status": sample.get("status"), "items": items}
        return ReadSlice({"context_evidence": evidence}, resume_after=0)

    first_part = next((part for part in metadata.get("parts", ()) if part.get("number") == 1), None)
    if ("vision" not in evidence and first_part is not None and not evidence.get("text")
            and lease is not None and lease.payload["exploration"].get("seed") and callable(self.vision_provider)):
        from fat_fish.external_platform.bili_video_vision import analyze_public_video, vision_config

        def may_upload():
            plan = lease.payload["exploration"]
            return (self.store.authorizes_effect(lease) and self._account_current(lease.payload)
                    and self.authorized(self._source_message(lease.payload), lease.payload["principal"])
                    and self._exploration_live(plan, lease.payload["principal"]))

        config = vision_config()
        if config and await authorize():
            observed = await analyze_public_video(
                reference.url, cid=first_part["cid"], duration=first_part["duration_seconds"], config=config,
                workspace=self.store.path.parent.resolve() / "ffa-public-vision",
                lookup=self.vision_provider, authorize=may_upload,
                claim=lambda: may_upload() and self.store.claim_media_dispatch(lease, "exploration_vision"),
                read_main_visual=len(metadata["parts"]) == 1 and first_part["duration_seconds"] <= 12,
            )
            evidence["vision"] = observed.get("vision", {"status": "unavailable"})
            if observed.get("status") == "complete" and observed.get("reading_mode") == "public_visual_main":
                evidence.update(coverage=observed["coverage"], status="complete",
                                reading_mode="public_visual_main", text=observed["text"])
                return ReadSlice({"summary_evidence": evidence}, resume_after=0)
            return ReadSlice({"context_evidence": evidence}, resume_after=0)
    if "local_media" not in evidence and first_part is not None:
        snapshot = json.loads(await focused_video_read(
            reference.url, {"frames", "audio"}, 1, account_reads=True, authorize=authorize, preloaded=evidence,
        ))
        if snapshot.get("read_throttled"):
            return ReadSlice({"source": source, "status": "unavailable", "reason": "exploration_platform_restricted"},
                             failed=True)
        if snapshot.get("frames", {}).get("status") == "requires_queued_analysis":
            if not await authorize():
                raise PermissionError("Exploration grant changed")
            media = await read_video_frames(
                reference.url, cid=first_part["cid"], duration=first_part["duration_seconds"], include_audio=True,
                public_workspace=self.store.path.parent.resolve() / "ffa-public-exploration",
            )
            if not await authorize():
                raise PermissionError("Exploration grant changed")
            audio = media.get("audio", {})
            evidence["local_media"] = {"status": media.get("status"), "frame_seconds": media.get("requested_sample_seconds"),
                                       "audio_signal": audio.get("status")}
            return ReadSlice({"context_evidence": evidence}, resume_after=0)

    description = evidence.get("description") or ""
    if not isinstance(description, str) or sensitive_information(description):
        description = ""
    description = description.strip()[:500]
    title = metadata.get("title")
    title_available = (owner_interest and isinstance(title, str) and title.strip()
                       and not sensitive_information(title))
    if not (title_available or description or evidence.get("text")
            or evidence.get("vision", {}).get("observations")
            or any(evidence[name]["items"] for name in ("comments", "danmaku"))):
        return ReadSlice({"source": source, "status": "unavailable", "reason": "exploration_evidence_unavailable"},
                         failed=True)
    projected = {key: evidence[key] for key in ("collected_at", "subtitle_read", "subtitle_parts",
                                                 "subtitle_resume", "comments", "danmaku", "local_media", "vision")
                 if key in evidence}
    projected.update(source=source, metadata={key: metadata[key] for key in ("title", "author", "duration_seconds")
                                              if key in metadata},
                     description=description, text=evidence.get("text", ""), status="partial",
                     origin="bot_exploration", authentication="anonymous", reading_mode="public_context_sample",
                     coverage="仅使用实际取得的公开标题、简介、部分字幕和互动样本。讨论反映观众观点，不能当成画面或声音。"
                              "本地抽帧和音频信号只证明取样，不代表理解画面、听懂声音或完整阅读。")
    progress = {"summary_evidence": projected}
    if owner_interest and first_part is not None:
        progress["recommendation_subtitle_part"] = {
            key: first_part[key] for key in ("number", "cid", "duration_seconds") if key in first_part
        }
    return ReadSlice(progress, resume_after=0)


async def explore_slice(self, lease, scope, authorize):
    plan = lease.payload["exploration"]
    checkpoint = lease.checkpoint or {}
    owner_interest = plan.get("kind") == "owner"
    if not await authorize():
        raise PermissionError("Exploration grant changed")
    if "batch_selection" in checkpoint:
        if not await asyncio.to_thread(self.store.submit_exploration_items, lease, checkpoint["batch_selection"]):
            raise PermissionError("Exploration lease changed")
        return ReadSlice({"batch_wait": True}, resume_after=5)
    if checkpoint.get("batch_wait"):
        outcomes = await asyncio.to_thread(self.store.exploration_item_results, lease.task_id)
        if any(state in {"queued", "leased", "cancelling"} for state, _ in outcomes):
            return ReadSlice(checkpoint, resume_after=5)
        return ReadSlice({"status": "batch_complete", "attempted": len(outcomes),
                          "recommendation_review": bool(plan.get("deliver_on_complete")),
                          "items": [item for state, item in outcomes
                                    if state == "succeeded" and item.get("status") in {"complete", "partial"}]})
    if "subtitle_parts_pending" in checkpoint:
        return await self._explore_subtitle_parts(checkpoint["subtitle_parts_pending"], authorize)
    if "context_evidence" in checkpoint:
        return await self._explore_public_context(checkpoint, authorize, owner_interest=owner_interest, lease=lease)
    selection = checkpoint.get("selection") or plan.get("seed") or plan.get("batch_target")
    if selection:
        reference = bilibili_read.resolve(selection)
        if reference is None or reference.kind not in {"video", "dynamic"}:
            raise ValueError("Invalid selected candidate")
        if reference.kind == "video" and reference.native_id.startswith("av"):
            resolved = await bilibili_read.canonical_video_reference(reference)
            if not await authorize():
                raise PermissionError("Exploration grant changed")
            if resolved is None:
                return ReadSlice({"status": "unavailable", "reason": "video_source_unverified"}, failed=True)
            reference = resolved
        if plan.get("batch_parent"):
            try:
                await asyncio.to_thread(bilibili_read._check_bili_cooldown)
            except bilibili_read.BiliTrafficPaused:
                return ReadSlice({"status": "paused", "reason": "B 站暂时限制了读取。"})
        principal = lease.payload.get("principal")
        explicit = bool(plan.get("seed"))
        verify_explicit = explicit and self.lookup_public_card is not None
        preloaded = None
        if verify_explicit and reference.kind == "dynamic":
            card = await self.lookup_public_card(reference.url)
            if not await authorize():
                raise PermissionError("Exploration grant changed")
            if (card and card.get("url") == reference.url and card.get("synopsis")
                    and (card.get("provenance") or {}).get("coverage") == "dynamic_body"):
                from fat_fish.external_platform.bili_card_evidence import evidence_versions

                preloaded = json.loads(await bilibili_read.read_target(
                    reference.url, include_comments=True, public_only=True,
                ))
                if not await authorize():
                    raise PermissionError("Exploration grant changed")
                provenance = card.get("provenance") or {}
                if provenance in evidence_versions(reference, preloaded):
                    return ReadSlice(self._compact_exploration({
                        **preloaded, "origin": "bot_exploration", "summary": {
                            "status": "generated", "text": card["synopsis"],
                        }, "experience": "duplicate",
                    }))
        if await asyncio.to_thread(self.store.exploration_source_seen, plan["bot"], principal,
                                   reference.url, task=lease.task_id, explicit=explicit, refresh=verify_explicit):
            return ReadSlice({"status": "skipped", "reason": "source_already_explored"})
        if reference.kind == "video" and not explicit:
            try:
                views = await read_video_play_count(reference.url)
            except bilibili_read.BiliTrafficPaused:
                return ReadSlice({"status": "paused", "reason": "exploration_platform_restricted"})
            if not await authorize():
                raise PermissionError("Exploration grant changed")
            if views is None:
                return ReadSlice({"status": "skipped", "reason": "video_views_unavailable"})
            if views < MIN_EXPLORATION_VIDEO_VIEWS:
                return ReadSlice({"status": "skipped", "reason": "video_views_too_low"})
        if not await asyncio.to_thread(
            self.store.reserve_exploration_source, plan["bot"], reference.url, lease.task_id,
            principal=principal, explicit=explicit, refresh=verify_explicit,
        ):
            return ReadSlice({"status": "skipped", "reason": "source_already_explored"})
        reading_private = (explicit or owner_interest or reference.kind == "video") and await asyncio.to_thread(
            self._private_exploration_allowed, plan, principal,
        )
        if reference.kind == "video":
            from fat_fish.integrations.bili_chat_video import video_overview
            evidence, _ = await video_overview(reference.url, account_reads=False, authorize=authorize, extended=True)
        else:
            evidence = preloaded
            if evidence is None:
                evidence = json.loads(await bilibili_read.read_target(
                    reference.url, include_comments=True, public_only=True,
                ))
        if (reference.kind == "dynamic" and reading_private and evidence.get("status") != "complete"
                and evidence.get("status") in {"partial", "unavailable"} and await authorize()):
            private_doc = json.loads(await bilibili_read.read_target(reference.url, include_comments=True,
                                                                     owner_dynamic=True, public_only=False))
            if (private_doc.get("status") == "complete" and private_doc.get("authentication") == "verified_bot"
                    and private_doc.get("source") == evidence.get("source")):
                evidence = private_doc
        if not await authorize():
            raise PermissionError("Exploration grant changed")
        if evidence.get("status") in {"partial", "complete"} and (
                permits_summary_evidence(evidence) or reading_private and evidence.get("authentication") == "verified_bot"
        ):
            if owner_interest and evidence.get("subtitle_read") == "cooldown":
                return ReadSlice({"source": evidence["source"], "status": "paused", "reason": "B 站暂时限制了读取。"})
            parts = evidence.get("metadata", {}).get("parts", [])
            if reference.kind == "video" and parts and len(parts) == evidence["metadata"].get("part_count"):
                resume = await asyncio.to_thread(
                    self.store.resumable_exploration_parts, lease.task_id, plan["bot"], reference.url,
                )
                signature = video_signature(evidence)
                collected = resume.get("collected", []) if resume.get("signature") == signature else []
                return ReadSlice({"subtitle_parts_pending": {"base": evidence, "collected": collected,
                                                              "account_reads": reading_private}}, resume_after=0)
            if (reference.kind == "video" and evidence["status"] == "partial" and evidence.get("metadata", {}).get("aid")
                    and evidence.get("subtitle_read") not in {"cooldown", "source_unverified"}):
                return ReadSlice({"context_evidence": evidence}, resume_after=0)
            return ReadSlice({"summary_evidence": {**evidence, "origin": "bot_exploration"}}, resume_after=0)
        return ReadSlice(evidence, failed=True)
    if owner_interest:
        return await self._owner_candidate_slice(lease, checkpoint, authorize)
    if "candidates" in checkpoint:
        shortlist = min(plan.get("videos_per_run", DEFAULT_EXPLORATION_VIDEOS), MAX_EXPLORATION_VIDEOS)
        items = checkpoint["candidates"][:shortlist]
        if not items:
            return ReadSlice({"status": "skipped", "reason": "candidates_exceed_read_budget"})
        probes = checkpoint.get("subtitle_probes", [])
        outcome = await bilibili_read.probe_public_video_subtitles(items[len(probes)]["url"])
        if not await authorize():
            raise PermissionError("Exploration grant changed")
        if outcome == "blocked":
            return ReadSlice({"status": "unavailable", "reason": "subtitle_catalog_blocked"}, failed=True)
        probes = [*probes, outcome if outcome in {"listed", "empty", "over_budget"} else "unavailable"]
        if len(probes) < len(items):
            return ReadSlice({"candidates": items, "subtitle_probes": probes}, resume_after=0)
        readable = [item if outcome == "listed" else {**item, "subtitle_catalog": outcome}
                    for item, outcome in zip(items, probes)]
        return ReadSlice({"readable_candidates": readable}, resume_after=0)
    if "readable_candidates" in checkpoint:
        items = checkpoint["readable_candidates"]
        maximum = min(len(items), plan.get("videos_per_run", 1))
        choose_many = getattr(self.summarizer, "choose_many", None)
        if maximum > 1 and callable(choose_many):
            choice = await choose_many(scope, plan["topic"], items, maximum, authorize)
            if not await authorize():
                raise PermissionError("Exploration grant changed")
            if not isinstance(choice, CandidateBatchChoice):
                return ReadSlice({"status": "unavailable", "reason": "runtime_unavailable"}, failed=True)
            if choice.reason:
                failed = choice.reason in {"runtime_unavailable", "invalid_candidates"}
                return ReadSlice({"status": "unavailable" if failed else "skipped", "reason": choice.reason},
                                 failed=failed)
            catalog = {row["url"]: row.get("subtitle_catalog") == "empty" for row in items}
            if (not 1 <= len(choice.urls) <= maximum or len(set(choice.urls)) != len(choice.urls)
                    or any(url not in catalog for url in choice.urls)):
                return ReadSlice({"status": "skipped", "reason": "invalid_choice"})
            if len(choice.urls) == 1:
                target = choice.urls[0]
                return ReadSlice({"selection": target, "no_public_track": catalog[target]}, resume_after=0)
            return ReadSlice({"batch_selection": [[url, catalog[url]] for url in choice.urls]}, resume_after=0)
        if not callable(getattr(self.summarizer, "choose", None)):
            return ReadSlice({"status": "unavailable", "reason": "runtime_unavailable"}, failed=True)
        choice = await self.summarizer.choose(scope, plan["topic"], items, authorize)
        if not await authorize():
            raise PermissionError("Exploration grant changed")
        if choice is None:
            choice = CandidateChoice(reason="runtime_unavailable")
        if isinstance(choice, CandidateChoice) and choice.reason is not None:
            failed = choice.reason in {"runtime_unavailable", "invalid_candidates"}
            return ReadSlice({"status": "unavailable" if failed else "skipped", "reason": choice.reason},
                             failed=failed)
        selection = choice.url if isinstance(choice, CandidateChoice) else choice
        if not isinstance(selection, str) or all(row["url"] != selection for row in items):
            return ReadSlice({"status": "skipped", "reason": "invalid_choice"})
        if any(item["url"] == selection and item.get("subtitle_catalog") == "empty" for item in items):
            return ReadSlice({"selection": selection, "no_public_track": True}, resume_after=0)
        return ReadSlice({"selection": selection}, resume_after=0)
    seen = await asyncio.to_thread(self.store.completed_exploration_videos, plan["bot"])
    result = await discover_videos(plan["topic"], seen)
    if not await authorize():
        raise PermissionError("Exploration grant changed")
    if not result.get("items"):
        return ReadSlice(result, failed=result.get("status") == "unavailable")
    items = await self._filter_exploration_candidates(lease, result["items"])
    if not items:
        return ReadSlice({"status": "skipped", "reason": "no_new_candidate"})
    return ReadSlice({"candidates": items}, resume_after=0)


def private_exploration_allowed(self, plan, principal):
    if not plan.get("deliver_on_complete"):
        return bool(plan.get("seed") or (plan.get("kind") == "assistant" and plan.get("bot")
                    and plan["bot"] == os.getenv("FFA_BILI_BOT_UID")
                    and os.getenv("FFA_BILI_RUNTIME_DISABLED") != "1"))
    delivery = self.store.recommendation_plans(principal).get(principal)
    return (delivery is not None and delivery["config"].get("channel", "here") in
            {"here", "qq", "lark", "bilibili_dm"})


def compact_exploration(evidence):
    if evidence.get("origin") != "bot_exploration" or not isinstance(evidence.get("text"), str):
        return evidence
    return {**evidence, "text": evidence["text"][:1200]}


def summary_material(result):
    evidence = {key: value for key, value in result.items() if key != "subtitle_resume"}
    if len(json.dumps(evidence, ensure_ascii=False, allow_nan=False)) <= 11000:
        return evidence
    keep = ("source", "authentication", "status", "origin", "reading_mode", "text",
            "description", "coverage", "vision", "collected_at")
    material = {name: evidence[name] for name in keep if name in evidence}
    material["metadata"] = {key: value for key, value in result.get("metadata", {}).items()
                            if key in {"title", "author", "duration_seconds", "part_count"}}
    return material


async def summarize_segments(checkpoint, scope, summarize, authorize):
    """One bounded model call per queue lease; compact recursively before final synthesis."""
    result = checkpoint["summary_evidence"]
    progress = checkpoint.get("summary_segments") or {}
    text = progress.get("text", result.get("text"))
    if not isinstance(text, str) or len(text) <= 4400:
        return None, summary_material(result)
    start = progress.get("offset", 0)
    stop = min(start + 4400, len(text))
    material = {
        "source": result["source"], "authentication": result.get("authentication"),
        "status": "partial", "origin": result.get("origin"),
        "metadata": {key: value for key, value in result.get("metadata", {}).items()
                     if key in {"title", "author", "duration_seconds"}},
        "reading_mode": result.get("reading_mode"), "text": text[start:stop],
        "coverage": "只概括本段实际内容。",
    }
    segment_scope = SessionScope(scope.instance, scope.principal, scope.conversation,
                                 f"{scope.task}:segment:{progress.get('level', 0)}:{start}")
    summary = await summarize(segment_scope, material, authorize)
    if not await authorize():
        raise PermissionError("Owner external read grant changed")
    if summary.get("status") != "generated" or not isinstance(summary.get("text"), str) or not summary["text"].strip():
        return ReadSlice({**compact_exploration(result), "summary": summary}), None
    shortened = [*progress.get("summaries", ()), summary["text"][:420]]
    if stop < len(text):
        return ReadSlice({**checkpoint, "summary_segments": {**progress, "offset": stop,
                                                               "summaries": shortened}}, resume_after=0), None
    combined = "\n".join(shortened)
    if len(combined) > 4400:
        return ReadSlice({**checkpoint, "summary_segments": {
            "text": combined, "level": progress.get("level", 0) + 1,
        }}, resume_after=0), None
    return None, summary_material({**result, "text": combined})


async def filter_exploration_candidates(self, lease, items):
    bot = lease.payload["exploration"]["bot"]
    principal = lease.payload.get("principal")
    candidates = [
        (item, reference.url)
        for item in items
        if (type(views := item.get("views")) is not int or views >= MIN_EXPLORATION_VIDEO_VIEWS)
        and (reference := bilibili_read.resolve(item["url"]))
    ]
    seen = await asyncio.to_thread(self.store.exploration_seen_sources, bot, principal,
                                   tuple(url for _, url in candidates))
    return [item for item, url in candidates if url not in seen]


async def owner_candidate_slice(self, lease, checkpoint, authorize):
    plan = lease.payload["exploration"]
    limit = min(plan.get("videos_per_run", DEFAULT_EXPLORATION_VIDEOS), MAX_EXPLORATION_VIDEOS)
    if "candidates" in checkpoint or "readable_candidates" in checkpoint:
        lanes = [(plan["topic"], checkpoint.get("candidates", checkpoint.get("readable_candidates", ())))]
    else:
        topics = (plan.get("topics") or [plan["topic"]])[:limit]
        lanes = checkpoint.get("topic_candidates", [])
        if len(lanes) < len(topics):
            topic = topics[len(lanes)]
            result = await search_videos(topic)
            if not await authorize():
                raise PermissionError("Exploration grant changed")
            if result.get("status") == "unavailable":
                return ReadSlice(result, failed=True)
            lanes = [*lanes, [topic, result.get("items", [])]]
            if len(lanes) < len(topics):
                return ReadSlice({"topic_candidates": lanes}, resume_after=0)
    candidates = {}
    remaining = deque()
    delivered = await asyncio.to_thread(self.store.recommendation_exclusions, lease.payload["principal"])
    for topic, items in lanes:
        eligible = await self._filter_exploration_candidates(lease, items)
        eligible.sort(key=lambda item: bilibili_read.resolve(item["url"]).url in delivered)
        remaining.append((topic, iter(eligible)))
    while remaining and len(candidates) < limit:
        topic, items = remaining.popleft()
        for item in items:
            ref = bilibili_read.resolve(item["url"])
            if ref is None or ref.kind != "video" or ref.url in candidates:
                continue
            candidates[ref.url] = (item.get("subtitle_catalog") == "empty", topic)
            remaining.append((topic, items))
            break
    if not candidates:
        return ReadSlice({"status": "skipped", "reason": "no_new_candidate"})
    return ReadSlice({"batch_selection": [[target, *detail] for target, detail in candidates.items()]},
                     resume_after=0)


async def read_private_recommendation_subtitles(target, public, part, authorize):
    from fat_fish.integrations.bili_chat_video import read_video_subtitle_part, video_overview
    from fat_fish.memory.experience import sensitive_information

    reference = bilibili_read.resolve(target)
    if reference is None or reference.kind != "video" or reference.url != target:
        return None
    try:
        async with asyncio.timeout(25):
            if part:
                reading = await read_video_subtitle_part(
                    reference, part, account_reads=True, authorize=authorize, include_incomplete=True,
                    public_attempt={"subtitle_read": public.get("subtitle_read", "unavailable")},
                )
                if reading.get("authentication") != "verified_bot":
                    return None
                track = reading.get("subtitles")
            else:
                document, _ = await video_overview(target, account_reads=True, authorize=authorize, public=public)
                if (document.get("authentication") != "verified_bot"
                        or document.get("status") not in {"partial", "complete"}
                        or not matches_source(document, reference)):
                    return None
                track = document.get("subtitles")
    except (OSError, ValueError):
        return None
    if not isinstance(track, dict) or not isinstance(track.get("sample"), list):
        return None
    lines = []
    for cue in track["sample"][:400]:
        raw = cue.get("text") if isinstance(cue, dict) else None
        if isinstance(raw, str) and raw.strip() and not sensitive_information(raw):
            lines.append(" ".join(raw.split())[:100])
    excerpt = "\n".join(lines)
    if len(lines) > PRIVATE_RECOMMENDATION_SUBTITLE_LINES or len(excerpt) > PRIVATE_RECOMMENDATION_SUBTITLE_CHARS:
        # Keep every cue for short videos. Sample longer tracks across their timeline,
        # with adjacent cues so the model can follow each scene's dialogue.
        groups = 6
        group_size = min((len(lines) + groups - 1) // groups, PRIVATE_RECOMMENDATION_SUBTITLE_LINES // groups)
        starts = [index * (len(lines) - group_size) // (groups - 1) for index in range(groups)]
        indexes = sorted({index for start in starts for index in range(start, start + group_size)})
        line_budget = min(100, (PRIVATE_RECOMMENDATION_SUBTITLE_CHARS + 1) // len(indexes) - 1)
        excerpt = "\n".join(lines[index][:line_budget] for index in indexes)
    return ({"subtitles": excerpt, "basis": "肥鱼助手登录后取得的首分 P 字幕片段"} if excerpt else None)


async def summarize_or_recommend(self, lease, message, session_scope, checkpoint, can_read, public_writer):
    seed = lease.payload
    plan = seed.get("exploration")
    skip_top_level_comment = False
    # Expired delivery permission must not cancel an independently authorised read.
    expired = False
    if plan and plan.get("deliver_on_complete") and self.recommendations is not None:
        plans = await asyncio.to_thread(self.store.recommendation_plans, seed["principal"])
        delivery = plans.get(seed["principal"])
        expired = bool(delivery and delivery["config"]["expires"] <= self.store.clock())
    if "recommendation_evidence" in checkpoint:
        evidence = checkpoint["recommendation_evidence"]
        if (not expired and plan and plan.get("kind") == "owner" and plan.get("deliver_on_complete")
                and self.recommendations is not None
                and await asyncio.to_thread(self.store.authorizes_effect, lease)):
            render = getattr(public_writer, "suggest_recommendation", None) if self.public_text is not None else None
            if callable(render) and "recommendation_draft" not in checkpoint:
                from fat_fish.tasks.recommendations import _fresh_video_candidate

                candidate = _fresh_video_candidate(evidence, allow_private=True)
                if candidate is not None:
                    plans = await asyncio.to_thread(self.store.recommendation_plans, seed["principal"])
                    delivery = plans.get(seed["principal"])
                    private = delivery is not None and delivery["config"].get("channel", "here") in {
                        "here", "qq", "lark", "bilibili_dm",
                    }

                    def private_delivery_current():
                        active = self.store.recommendation_plans(seed["principal"]).get(seed["principal"])
                        return (active == delivery and active["config"].get("bot") == plan["bot"]
                                and active["config"].get("expires", 0) > self.store.clock()
                                and self.store.authorizes_effect(lease))

                    async def can_render():
                        return await can_read() and (
                            not private or await asyncio.to_thread(private_delivery_current)
                        )

                    if not await can_render():
                        raise PermissionError("Recommendation grant changed")
                    if candidate.get("private_evidence") and not private:
                        candidate = None
                    private_options = {}
                    if private and evidence.get("status") == "partial" and "subtitle_parts" not in evidence:
                        excerpt = await self._read_private_recommendation_subtitles(
                            candidate["target"], evidence, checkpoint.get("recommendation_subtitle_part"), can_render,
                        )
                        if not await can_render():
                            raise PermissionError("Private recommendation grant changed")
                        if excerpt:
                            private_options["private_evidence"] = excerpt
                    draft = (await render(session_scope, candidate, can_render, private=private, **private_options)
                             if candidate is not None else None)
                    if not await can_render():
                        raise PermissionError("Owner external read grant changed")
                    return ReadSlice({**checkpoint, "recommendation_draft": draft,
                                      "private_persona_plan_revision": delivery["revision"] if private and draft else None},
                                     resume_after=0)
            draft = checkpoint.get("recommendation_draft") or checkpoint.get("prepared_recommendation_intro")
            queued = await asyncio.to_thread(self.recommendations.enqueue_exploration_candidate,
                                    message, seed["principal"], lease.task_id, evidence,
                                    interest_revision=plan["revision"], exploration_revision=plan.get("schedule"),
                                    message_text=draft,
                                    private_persona_plan_revision=checkpoint.get("private_persona_plan_revision"))
            if isinstance(queued, str):
                skip_top_level_comment = (await asyncio.to_thread(self.store.recommendation_channel, queued)
                                          == "bilibili_mention")
            if queued and evidence.get("status") == "partial" and await can_read():
                from fat_fish.tasks.recommendations import _natural_recommendation_text

                if preview := _natural_recommendation_text(draft):
                    # This result is visible only in the originating owner's task scope.
                    # Keep it out of the public evidence used by memory and engagement.
                    evidence = {**evidence, "recommendation_preview": preview}
    else:
        result = checkpoint["summary_evidence"]
        private = result.get("authentication") == "verified_bot" and (
            plan is not None and await asyncio.to_thread(self._private_exploration_allowed, plan, seed["principal"])
        )
        if not permits_summary_evidence(result) and not private:
            return ReadSlice({**result, "summary": {"status": "unavailable", "reason": "public_evidence_unverified"}})
        scope = SessionScope(session_scope.instance, session_scope.principal, session_scope.conversation,
                             lease.task_id + ":summary") if plan else session_scope
        assess = (not expired and plan and plan.get("kind") == "owner" and plan.get("deliver_on_complete")
                  and self.recommendations is not None and (result.get("source") or {}).get("kind") == "video")
        options = {}
        if assess:
            options["assess_recommendation"] = True
            if not plan.get("seed"):
                _, topics = await asyncio.to_thread(self._exploration_interests, "owner",
                                                    plan["bot"], seed["principal"])
                if topics:
                    options.update(recommendation_topic=plan.get("topic"), recommendation_topics=topics)
                else:
                    assess = False
                    options["assess_recommendation"] = False
        summarize = (getattr(public_writer, "summarize_private", None) if private
                     else getattr(self.summarizer, "summarize", None))
        if callable(summarize):
            pending, material = await self._summarize_segments(checkpoint, scope, summarize, can_read)
            if pending is not None:
                return pending
            summary = await summarize(scope, material, can_read, **options)
        else:
            summary = {"status": "unavailable", "reason": "runtime_disabled"}
        if not await can_read():
            raise PermissionError("Owner external read grant changed")
        evidence = {**result, "summary": summary}
        if assess and summary.get("recommendation_eligible") is True:
            intro = summary.get("recommendation_text")
            evidence["summary"] = {key: value for key, value in summary.items() if key != "recommendation_text"}
            progress = {"recommendation_evidence": evidence, "prepared_recommendation_intro": intro}
            if part := checkpoint.get("recommendation_subtitle_part"):
                progress["recommendation_subtitle_part"] = part
            return ReadSlice(progress, resume_after=0)
    if expired:
        evidence = {**evidence, "recommendation_skipped": "expired"}
    if (plan and evidence.get("status") == "partial" and self.memory_handoff is not None
            and evidence.get("reading_mode") in {"account_subtitles", "public_context_sample"}
            and (evidence.get("summary") or {}).get("status") == "generated"):
        return ReadSlice({"experience_evidence": evidence}, resume_after=0)
    if (plan and evidence.get("status") == "complete"
            and (evidence.get("reading_mode") not in {"public_subtitles", "account_subtitles"}
                 or evidence["summary"].get("status") == "generated")
            and any(service is not None for service in
                    (self.memory_handoff, self.autonomous_comments, self.autonomous_likes, self.autonomous_favorites))):
        return ReadSlice({"experience_evidence": evidence, "skip_top_level_comment": skip_top_level_comment},
                         resume_after=0)
    return ReadSlice(self._compact_exploration(evidence))


async def finish_experience(self, lease, message, read_granted, can_read, public_writer):
    seed = lease.payload
    plan = seed.get("exploration")
    evidence = lease.checkpoint["experience_evidence"]
    outcome = (await self.memory_handoff(message, seed["principal"], lease.task_id, evidence, can_read)
               if self.memory_handoff is not None else "disabled")
    if not await can_read():
        raise PermissionError("Exploration memory grant changed")
    evidence = {**evidence, "experience": outcome}
    if evidence.get("status") == "partial":
        # Never grant public engagement or infer new interests from a partial read.
        return ReadSlice(self._compact_exploration(evidence))
    if outcome in {"accepted", "duplicate"}:
        if not plan or plan.get("kind") != "owner":
            await self._learn_from_reading(evidence, read_granted)
    if evidence.get("authentication") == "anonymous":
        target = evidence.get("source", {}).get("url")
        if self.reading_recall and target and outcome in {"accepted", "duplicate"}:
            from fat_fish.memory.reading_recall import references

            # Preserve the independent summary. The comment writer fetches live
            # material again rather than trusting historical prose in a checkpoint.
            hits = await self.reading_recall.related_readings(
                target, (evidence.get("metadata") or {}).get("title"),
                (evidence.get("summary") or {}).get("text") or evidence.get("text"))
            if hits:
                evidence["related_readings"] = references(hits)
        if (not lease.checkpoint.get("skip_top_level_comment")
                and outcome in {"accepted", "duplicate"} and target and self.card_indexed is not None
                and self.autonomous_comments is not None
                and await asyncio.to_thread(self.autonomous_comments.target_allowed,
                                            evidence.get("metadata", {}).get("author_id"))):
            revision = await asyncio.to_thread(self.autonomous_comments.revision)
            if revision is not None:
                card = sha256(key("bot-exploration", lease.task_id, target).encode()).hexdigest()
                return ReadSlice({"card_comment": card, "suggest_comment": evidence,
                                  "revision": revision}, resume_after=0)
        if (self.card_indexed is not None and outcome in {"accepted", "duplicate"} and target
                and callable(getattr(public_writer, "suggest_engagement", None))):
            actions = await asyncio.to_thread(self._engagement_revisions, seed["principal"], evidence)
            actions.pop("comment", None)
            if actions:
                card = sha256(key("bot-exploration", lease.task_id, target).encode()).hexdigest()
                return ReadSlice({"engagement_evidence": evidence, "engagement_revisions": actions,
                                  "engagement_card": card}, resume_after=0)
        if self.card_indexed is None and callable(getattr(public_writer, "suggest_engagement", None)):
            actions = await asyncio.to_thread(self._engagement_revisions, seed["principal"], evidence)
            if lease.checkpoint.get("skip_top_level_comment"):
                actions.pop("comment", None)
            if actions:
                return ReadSlice({"engagement_evidence": evidence, "engagement_revisions": actions},
                                 resume_after=0)
        elif (self.card_indexed is None and self.autonomous_comments is not None
              and not lease.checkpoint.get("skip_top_level_comment")):
            revision = await asyncio.to_thread(self.autonomous_comments.revision)
            if revision is not None:
                return ReadSlice({"suggest_comment": evidence, "revision": revision}, resume_after=0)
    return ReadSlice(self._compact_exploration(evidence))
