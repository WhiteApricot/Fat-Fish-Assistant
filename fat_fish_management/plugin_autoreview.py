"""Review staged market packages before handing the same directory to AstrBot."""
import asyncio
import logging
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from fat_fish_management import plugin_overlay as overlay, plugin_review as review
from fat_fish_management.plugin_compatibility import source_key
from fat_fish_management.plugin_inventory import atomic_json, fingerprint

log = logging.getLogger(__name__)


def cache(instance, package, proposal, source, expected):
    parent = instance / "private/market-staged"
    parent.mkdir(exist_ok=True)
    if parent.is_symlink() or parent.is_junction():
        raise ValueError("暂存目录不可用")
    target = parent / proposal["sha256"]
    if target.is_symlink() or target.is_junction():
        raise ValueError("暂存目录不可用")
    with TemporaryDirectory(dir=parent) as scratch:
        folder = Path(scratch) / "entry"
        package_hash = fingerprint(package)
        shutil.copytree(package, folder / "package", symlinks=True)
        if fingerprint(folder / "package") != package_hash:
            raise ValueError("暂存包已变化")
        # Drop query parameters and fragments, which may hold credentials.
        atomic_json(folder / "source.json", dict(
            name=proposal["plugin"], sha256=proposal["sha256"], release=proposal["release"],
            expected=expected, source=source_key(source) if source else "",
        ))
        if target.exists():
            target.rename(Path(scratch) / "old")
        folder.rename(target)


async def _select_patch(instance, proposal):
    from fat_fish_management.plugin_adapter_plan import plan_adaptation
    reason = proposal["adjustment"]
    patch = review.ADJUSTMENTS[reason]
    evidence = {k: proposal[k] for k in ("plugin", "sha256", "release", "astrbot", "aliases")}
    evidence.update(native="pass", managed=reason, native_settings="insufficient")
    plan = await asyncio.wait_for(
        plan_adaptation(instance, proposal, evidence, allowed=(patch,)), timeout=80)
    if plan["decision"] == "adapt" and plan["patches"] == [patch]:
        return plan


async def review_install(instance, manager, row, package, source, expected):
    try:
        overlay.request_review(instance, row)
        return
    except overlay.PendingReview as notice:
        if not hasattr(manager, "_pm_lock"):
            raise
        pending = notice
    proposal = overlay.draft(instance, row)
    plan = None
    numbered = review.numbered(proposal)
    local = numbered and proposal["adjustment"] == "command_conflict"
    if proposal.get("data_bindings"):
        # Source assistance requires an explicit, version-bound desktop decision.
        await asyncio.to_thread(cache, instance, package, proposal, source, expected)
        record = review._request(instance, row["name"], row["sha256"])
        atomic_json(review._path(instance, row["name"]), {
            **record, "numbered": numbered,
            "analysis": "尚未发送源码，也未安装。需要先确认数据保存方案。",
        })
        raise pending
    if local:
        plan = {"decision": "adapt", "patches": ["command_alias"],
                "summary": "原有指令保持不变，新插件的重名指令已加数字后缀。"}
    elif proposal.get("adjustment") in ("managed_storage", "stale_receipt"):
        # These fixed, previously validated plans preserve user-visible behavior.
        patch = review.ADJUSTMENTS[proposal["adjustment"]]
        plan = {"decision": "adapt", "patches": [patch],
                "summary": "临时图片存入插件数据目录。" if patch == "data_directory" else "保留现有指令名。"}
    elif proposal.get("adjustment"):
        try:
            plan = await _select_patch(instance, proposal)
        except (TimeoutError, ValueError, RuntimeError, OSError):
            log.warning("No verified compatibility plan")
        if plan is None:
            raise overlay.UnavailablePlan()
    level = review.review_level(proposal)
    if level == "blocked":
        raise overlay.UnavailablePlan()
    # The model can advise about the impact, but cannot add permissions,
    # veto ordinary capabilities or waive an actual change in behavior.
    allowed = level == "notice"
    if allowed:
        result = {"summary": "保留插件原有功能。"}
    else:
        try:
            result = await asyncio.wait_for(review.analyze_decision(instance, proposal), timeout=80)
        except Exception as exc:
            log.warning("Market advice unavailable (%s)", type(exc).__name__)
            result = {"summary": "暂时没有补充建议，请根据下面列出的变化决定是否安装。"}
    record = review._request(instance, row["name"], row["sha256"])
    if record["proposal"] != proposal:
        raise ValueError("审核内容已变化")
    label = "自动审核通过" if allowed else "需要确认"
    atomic_json(review._path(instance, row["name"]), {
        **record, "numbered": numbered, **({"adapter_plan": plan} if plan else {}),
        "analysis": f"{label}。{result['summary']}" + (plan["summary"] if plan else ""),
        "suggestion": result.get("suggestion", ""),
    })
    if allowed:
        overlay.approve(instance, row, proposal["sha256"])
        overlay.require_review(instance, row)
        return
    try:
        await asyncio.to_thread(cache, instance, package, proposal, source, expected)
    except (OSError, ValueError) as exc:
        log.warning("Market staging unavailable (%s)", type(exc).__name__)
        pending.public_message += " 暂存未完成，批准后需回市场重试。"
    raise pending
