"""Local handoff from desktop approval to the running native plugin manager."""
import asyncio
from contextvars import ContextVar
import json
import logging
import re
import secrets
import shutil
import sys
import time
import weakref

from fat_fish_management import plugin_overlay, plugin_review, plugin_transaction
from fat_fish_management.plugin_compatibility import source_key
from fat_fish_management.plugin_inventory import atomic_json, inventory

_log = logging.getLogger(__name__)
_active = ContextVar("ffa_approved_install", default=None)
_workers = weakref.WeakKeyDictionary()


def _cache(instance, proposal):
    folder = instance / "private/market-staged" / proposal["sha256"]
    package = folder / "package"
    if not package.is_dir() or any(path.is_symlink() or path.is_junction()
                                   for path in (folder.parent, folder, package, folder / "source.json")):
        raise ValueError("暂存包不存在")
    data = json.loads((folder / "source.json").read_bytes())
    if (not isinstance(data, dict) or data.get("name") != proposal["plugin"]
            or data.get("sha256") != proposal["sha256"] or data.get("release") != proposal["release"]
            or data.get("expected") not in (None, proposal["plugin"])
            or not isinstance(data.get("source"), str)):
        raise ValueError("暂存来源与审批版本不符")
    source_key(data["source"])
    return package, data


def discard_staged(instance, proposal):
    """Remove only this pending package under the transaction lock."""
    folder = instance / "private/market-staged" / proposal["sha256"]
    if folder.exists() or folder.is_symlink() or folder.is_junction():
        package, _ = _cache(instance, proposal)
        package.parent.resolve().relative_to(instance.resolve() / "private/market-staged")
        shutil.rmtree(package.parent)


def enqueue(instance, proposal):
    """Called under .plugin-lock. Bind one request to this approval and this cache."""
    try:
        _, data = _cache(instance, proposal)
        token = secrets.token_hex(16)
        request = instance / "private" / f"market-resume-{token}.json"
        current = inventory(instance).get(proposal["plugin"], {}).get("sha256")
        atomic_json(request, dict(name=proposal["plugin"], digest=proposal["sha256"],
                                  source=data, previous=current, expires=time.time() + 30))
        return request
    except (ValueError, OSError):
        return None


def result(request, timeout=8):
    """Never wait for the core while holding a transaction lock."""
    if request is None:
        return "已批准此版本。暂存包不可用，请返回 AstrBot 市场重新安装同一包。"
    deadline = time.monotonic() + timeout
    receipt = request.with_suffix(".result")
    while time.monotonic() < deadline:
        try:
            ok = json.loads(receipt.read_bytes())
            receipt.unlink(missing_ok=True)
            if ok is True:
                return "已批准并安装该版本。请在 AstrBot 已安装插件中查看。"
            return "已批准，但自动安装未完成。请在 AstrBot 市场重新安装同一版本。"
        except FileNotFoundError:
            time.sleep(0.15)
        except (OSError, ValueError):
            break
    return "已批准，尚未收到安装结果。请稍后刷新 AstrBot 已安装插件，若未安装请回市场重试。"


def _verify(instance, request):
    data = plugin_review._request(instance, request["name"], request["digest"])
    proposal = data["proposal"]
    plugin_overlay.require_review(instance, plugin_review._as_row(proposal))
    package, source = _cache(instance, proposal)
    current = inventory(instance).get(request["name"], {}).get("sha256")
    if (source != request["source"] or request["previous"] != current
            or request["expires"] < time.time() or not (proposal["review"] or proposal["aliases"])):
        raise ValueError("续装请求已失效")
    return package, proposal


def validate_resume(instance, candidate):
    """Recheck the normalized package within the actual transaction lock."""
    active = _active.get()
    if not active or active[0] is not asyncio.current_task():
        return
    request = active[1]
    _, proposal = _verify(instance, request)
    if (plugin_overlay.draft(instance, candidate) != proposal
            or candidate["source"] != source_key(request["source"]["source"])):
        raise ValueError("续装包与审批内容不一致")


async def _install(manager, instance, request):
    async with manager._pm_lock:
        package, proposal = _verify(instance, request)
        task = asyncio.current_task()
        source = plugin_transaction._origin.set((task, request["source"]["source"]))
        target = plugin_transaction._expected.set((task, request["name"]))
        active = _active.set((task, request))
        try:
            info = await manager._install_plugin_from_directory(str(package))
        finally:
            _active.reset(active)
            plugin_transaction._expected.reset(target)
            plugin_transaction._origin.reset(source)
        if inventory(instance).get(request["name"], {}).get("sha256") != request["digest"]:
            return False
        service = sys.modules.get("astrbot.dashboard.services.plugin_service")
        if service is not None:
            try:
                dashboard = service.PluginService(None, manager)
                repo = request["source"]["source"]
                await dashboard.persist_plugin_install_source(
                    info, {}, fallback_method="repository" if repo else "file",
                    repo_url=repo, download_url="",
                )
                await dashboard.sync_skills_after_plugin_change()
            except Exception as exc:
                _log.warning("Dashboard install metadata sync failed (%s)", type(exc).__name__)
        try:
            # Only remove an intact cache beneath this instance for the exact approval.
            _, source_data = _cache(instance, proposal)
            if source_data == request["source"]:
                await asyncio.to_thread(shutil.rmtree, package.parent)
        except (OSError, ValueError) as exc:
            _log.warning("Approved staging cleanup failed (%s)", type(exc).__name__)
        return True


async def consume(manager):
    instance = plugin_transaction.live_root(manager)
    for path in (instance / "private").glob("market-resume-*.json"):
        if not re.fullmatch(r"market-resume-[0-9a-f]{32}\.json", path.name) or path.is_symlink():
            continue
        try:
            request = json.loads(path.read_bytes())
            ok = await _install(manager, instance, request)
        except Exception as exc:
            _log.warning("Approved market installation failed (%s)", type(exc).__name__)
            ok = False
        path.unlink(missing_ok=True)
        atomic_json(path.with_suffix(".result"), ok)


def grant_initial_tools(instance, manager, row):
    """Snapshot the initial tools under the install lock, before publishing the receipt."""
    from fat_fish.permissions.plugin_tools import read_catalog, runtime_tools, tool_list

    name = row["name"]
    getter = getattr(manager.context, "get_llm_tool_manager", None)
    registered = []
    if getter:
        from astrbot.core.star.star_handler import star_map
        registered = runtime_tools(getter(), star_map).get(name, [])
    private = instance / "private"
    runtime = read_catalog(private)
    previous = runtime.pop(name, None)
    if set(registered) - set(row.get("tools", [])):
        runtime[name] = {"sha256": row["sha256"], "tools": registered}
    if previous != runtime.get(name):
        atomic_json(private / "plugin-runtime-tools.json", runtime)
    tools, catalog = tool_list(name, row, runtime)
    if not tools:
        return
    record = {"scope": "global", "sha256": row["sha256"]}
    if catalog:
        record["catalog"] = catalog
    grants = plugin_review._granted(instance)
    atomic_json(plugin_review._tools_file(instance), {**grants, name: record})


def _publish_tools(instance, registered):
    """Persist discovery only. An observed change always requires a fresh grant."""
    from fat_fish.permissions.plugin_tools import read_catalog
    from fat_fish_management.lifecycle_lock import exclusive

    with exclusive(instance, ".plugin-lock"):
        previous = read_catalog(instance / "private")
        updated = {}
        for name, row in inventory(instance).items():
            names = registered.get(name, [])
            if set(names) - set(row.get("tools", [])):
                updated[name] = {"sha256": row["sha256"], "tools": names}
        if previous == updated:
            return
        for name in previous.keys() | updated.keys():
            if previous.get(name) != updated.get(name):
                plugin_review.clear_tools(instance, name)
        atomic_json(instance / "private/plugin-runtime-tools.json", updated)


async def _listen(ref):
    previous = None
    while True:
        await asyncio.sleep(0.5)
        manager = ref()
        if manager is None:
            return
        try:
            await consume(manager)
            if not manager._pm_lock.locked():
                from astrbot.core.star.star_handler import star_map
                from fat_fish.permissions.plugin_tools import runtime_tools
                current = runtime_tools(manager.context.get_llm_tool_manager(), star_map)
                if current != previous:
                    await asyncio.to_thread(_publish_tools, plugin_transaction.live_root(manager), current)
                    previous = current
        except Exception as exc:
            _log.warning("Market approval handoff failed (%s)", type(exc).__name__)
        finally:
            del manager


def start(manager):
    """One listener per native manager. Idle listeners keep only a weak reference."""
    task = _workers.get(manager)
    if task is None or task.done():
        task = asyncio.create_task(_listen(weakref.ref(manager)))
        _workers[manager] = task
    return task
