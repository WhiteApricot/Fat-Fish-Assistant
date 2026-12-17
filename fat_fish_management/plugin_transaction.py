"""Native market changes. AstrBot owns the async manager lock, we own disk recovery."""
import asyncio
from contextlib import ExitStack, asynccontextmanager
from contextvars import ContextVar
from functools import wraps
import json
import os
from pathlib import Path
import secrets
import shutil
import sys

from fat_fish_management.lifecycle_lock import exclusive
from fat_fish_management.plugin_removal import Removal, restore_data
from fat_fish_management.plugin_normalize import normalized_package
from fat_fish_management import plugin_wheels, plugin_overlay
from fat_fish_management.plugin_compatibility import BlockedOperation, InvalidMetadata, NativeConflict, CommandSnapshot, inspect_package, verify_dependencies, source_key
from fat_fish_management.plugin_inventory import (
    PROTECTED, atomic_json, fingerprint, identifier, inventory, save,
)


def live_root(manager):
    instance = Path(os.environ["FEIYU_RUNTIME_ROOT"]).resolve()
    if Path(manager.plugin_store_path).resolve() != instance / "data/plugins":
        raise ValueError("插件目录不属于当前实例")
    return instance


def check_import(name, directory, *, activate=True):
    """Only bundled plugins may use the release dependency policy."""
    instance = Path(os.environ["FEIYU_RUNTIME_ROOT"])
    if name in PROTECTED:
        if not (Path(os.environ["FEIYU_SOURCE_ROOT"]).parent / "plugins" / name).is_dir():
            raise ValueError("受保护组件不在已核验发行包中")
        return False
    directory = Path(directory)
    records = inventory(instance)
    actual = None
    journal = instance / "private/plugin-journal.json"
    row = records.get(name)
    if journal.exists():
        change = json.loads(journal.read_text())
        if change["name"] == name:
            row = change["candidate"]
            previous = change["previous"]
            if previous and row:
                actual = fingerprint(directory)
                if actual != row["files"] and actual == previous["files"]:
                    row = previous
    if not row:
        # Optional pinned plugins are part of the verified release.
        if (Path(os.environ["FEIYU_SOURCE_ROOT"]).parent / "plugins" / name).is_dir():
            return False
        raise ValueError("缺少插件安装收据")
    plugin_overlay.require_review(instance, row)
    verify_dependencies(row)
    if (actual or fingerprint(directory)) != row["files"]:
        raise ValueError("插件文件或依赖与安装收据不符，请重新安装")
    if activate:
        if actual is not None:
            plugin_wheels.deactivate(directory)
        from fat_fish_management import plugin_service_adapter
        if row.get("adapter") == "service_guard":
            plugin_service_adapter.prepare(instance, name, row)
        else:
            plugin_service_adapter.deactivate(instance, name)
        plugin_wheels.activate(directory, row)
    return True


def prepare(instance, name, candidate, *, native=False, delete_data=False):
    identifier(name)
    journal = instance / "private/plugin-journal.json"
    if journal.exists():
        raise ValueError("请先恢复中断的插件事务")
    records = inventory(instance)
    previous = records.get(name)
    target = instance / "data/plugins" / name
    if previous:
        if fingerprint(target) != previous["files"]:
            raise ValueError("插件文件已变化，请先核验安装来源")
        if candidate and candidate["source"] != previous["source"]:
            raise ValueError("插件来源变化，请先卸载原版本并复核授权")
    elif target.exists() or not candidate:
        raise ValueError("不能替换或移除发行组件及未登记目录")
    token = secrets.token_hex(12)
    backup = instance / (".plugin-history-" + token)
    backup.mkdir()
    config = instance / "data/config" / f"{name}_config.json"
    if config.exists():
        shutil.copy2(config, backup / "config.json")
    if candidate:
        candidate = {**candidate, "previous": token if previous else None}
    change = {"name": name, "token": token, "previous": previous, "candidate": candidate}
    if delete_data:
        change["delete_data"] = True
    atomic_json(backup / "receipt.json", change)
    if previous and native:
        shutil.copytree(target, backup / "plugin", ignore=shutil.ignore_patterns("__pycache__"))
    atomic_json(journal, change)
    if previous and not native:
        target.rename(backup / "plugin")
    return change


def complete(instance, change, *, manager=None):
    records = inventory(instance)
    name = change["name"]
    if change["candidate"]:
        row = change["candidate"]
        if fingerprint(instance / "data/plugins" / name) != row["files"]:
            raise ValueError("插件加载后文件变化，已中止安装")
        records[name] = row
    else:
        records.pop(name, None)
    from fat_fish_management.plugin_review import clear_tools
    if (not change["candidate"] or not change.get("previous")
            or change["candidate"]["sha256"] != change["previous"]["sha256"]):
        clear_tools(instance, name)
        # Only a successful new market install can establish an initial scope.
        # Recovery, rollback and upgrades must never create a new grant.
        if manager is not None and change["candidate"] and not change.get("previous"):
            from fat_fish_management.plugin_resume import grant_initial_tools
            grant_initial_tools(instance, manager, row)
    save(instance, records)
    (instance / "private/plugin-journal.json").unlink()


def recover(instance):
    journal = instance / "private/plugin-journal.json"
    change = json.loads(journal.read_text())
    name = identifier(change["name"])
    token = change["token"]
    if len(token) != 24 or not all(c in "0123456789abcdef" for c in token):
        raise ValueError("插件事务编号无效")
    backup = instance / (".plugin-history-" + token)
    if json.loads((backup / "receipt.json").read_text()) != change:
        raise ValueError("插件事务与备份不符")
    target = instance / "data/plugins" / name
    config = instance / "data/config" / f"{name}_config.json"
    previous = change["previous"]
    if previous and not (backup / "plugin").exists() and fingerprint(target) == previous["files"]:
        # Crash before the first directory rename. The old version is still in place.
        complete(instance, {**change, "candidate": previous})
        return
    if previous and fingerprint(backup / "plugin") != previous["files"]:
        raise ValueError("插件备份损坏")
    if target.exists():
        target.rename(backup / ("failed-" + secrets.token_hex(6)))
    if previous:
        shutil.copytree(backup / "plugin", target, ignore=shutil.ignore_patterns("__pycache__"))
    if change.get("delete_data"):
        restore_data(instance, name, backup)
    if config.exists():
        config.rename(backup / ("failed-config-" + secrets.token_hex(6)))
    if (backup / "config.json").exists():
        shutil.copy2(backup / "config.json", config)
    complete(instance, {**change, "candidate": previous})


# The upstream manager owns download, extraction, locking, installation, reload
# and uninstall. Carry only the expected origin across its private staging call.
_origin = ContextVar("ffa_market_source", default=None)
_expected = ContextVar("ffa_market_update", default=None)


def repository(native):
    @wraps(native)
    async def wrapped(manager, repo_url, *args, **kwargs):
        source_key(repo_url)
        token = _origin.set((asyncio.current_task(), repo_url))
        try:
            return await native(manager, repo_url, *args, **kwargs)
        finally:
            _origin.reset(token)
    return wrapped


async def update(manager, plugin, proxy, download_url, repo_url):
    # Upstream updater.update deletes the installed directory before preflight.
    # Its install_plugin supports replacements and first stages the same archive.
    token = _expected.set((asyncio.current_task(), plugin.name))
    try:
        return await manager.install_plugin(repo_url or plugin.repo, proxy=proxy, download_url=download_url)
    finally:
        _expected.reset(token)


def _reserved_names(manager):
    if not hasattr(manager, "_load_plugin_metadata"):
        return set()
    from astrbot.core.star.filter.command import CommandFilter
    from astrbot.core.star.star_handler import star_handlers_registry
    from astrbot.core.star.star import star_map
    from fat_fish.commands.registry import ALIASES, ROUTES
    names = CommandSnapshot(set(ROUTES) | set(ALIASES))
    for handler in tuple(star_handlers_registry):
        for rule in handler.event_filters:
            if isinstance(rule, CommandFilter):
                owner = getattr(star_map.get(handler.handler_module_path), "name", "")
                if not any(rule.parent_command_names):
                    names.record(owner, rule._original_command_name, rule.get_complete_command_names())
                else:
                    names.record_child(owner, rule._original_command_name, rule.parent_command_names)
    return names


def _platform_snapshot(manager):
    """Reserve native, configured (including disabled) and already loaded adapters."""
    if not hasattr(manager, "_load_plugin_metadata"):
        return None, None
    try:
        from astrbot.core.platform import register
        platforms = manager.config["platform"]
        if not isinstance(platforms, list):
            return None, None
        directory = Path(register.__file__).parent / "sources"
        names = {p.name for p in directory.iterdir() if p.is_dir()}
        if not names:
            return None, None
        names.update({"qq_official", "qq_official_webhook", "webchat"})
        names.update(register.platform_cls_map)
        for item in platforms:
            names.add(item["type"])
            if item.get("id"):
                names.add(item["id"])
        plugins = {p.name for p in Path(manager.plugin_store_path).iterdir() if p.is_dir()}
        return names, plugins
    except (AttributeError, ImportError, KeyError, OSError, TypeError):
        return None, None


def installation(native):
    @wraps(native)
    async def wrapped(manager, plugin_path, ignore_version_check=False):
        task = asyncio.current_task()
        origin, expected = _origin.get(), _expected.get()
        preflight = True
        receipt = {}
        try:
            async with transaction(
                manager, staged=plugin_path, receipt=receipt,
                source=origin[1] if origin and origin[0] is task else "",
                expected=expected[1] if expected and expected[0] is task else None,
            ) as directory:
                preflight = False
                info = await native(manager, str(directory), ignore_version_check=ignore_version_check)
            if isinstance(info, dict) and receipt:
                return {**info, **receipt}
            return info
        except (BlockedOperation, InvalidMetadata, NativeConflict, plugin_overlay.PendingReview, plugin_overlay.UnavailablePlan) as exc:
            # The dashboard intentionally hides generic exceptions. Keep non-dashboard
            # installations independent of its optional imports and return only typed notices.
            service = sys.modules.get("astrbot.dashboard.services.plugin_service")
            if not preflight or service is None:
                raise
            raise service.PluginServiceError("FFA plugin preflight", public_message=exc.public_message) from exc
    return wrapped


@asynccontextmanager
async def transaction(manager, *, staged=None, source="", expected=None, remove=False, receipt=None,
                      delete_config=False, delete_data=False):
    instance = live_root(manager)
    with exclusive(instance, ".plugin-lock"), ExitStack() as staging:
        records = inventory(instance)
        if (instance / "private/plugin-journal.json").exists():
            raise ValueError("请先恢复中断的插件事务")
        removal = None
        candidate = None
        if remove:
            name = identifier(expected)
            if name not in records or records[name].get("name") != name:
                raise ValueError("只能卸载本机已登记的市场插件")
            removal = Removal(instance, manager, name, delete_config, delete_data)
        elif delete_config or delete_data:
            raise ValueError("只有卸载操作可删除插件数据")
        else:
            reserved = _reserved_names(manager)
            platform_names, plugin_names = _platform_snapshot(manager)

            def preflight():
                directory = staging.enter_context(normalized_package(Path(staged), instance / "private"))
                return directory, inspect_package(
                    directory, source, records, market_review=True, reserved=reserved, platform_names=platform_names,
                    plugin_names=plugin_names, wheelhouse=instance / "private/plugin-wheels", download=True,
                )

            worker = asyncio.create_task(asyncio.to_thread(preflight))
            try:
                directory, candidate = await asyncio.shield(worker)
            except asyncio.CancelledError:
                # A thread cannot be cancelled. Keep the private copy and lock until it stops.
                await asyncio.gather(worker, return_exceptions=True)
                raise
            name = candidate["name"]
            from fat_fish_management import plugin_resume
            if expected is not None and expected != name:
                raise ValueError("更新包标识与原插件不符")
        if candidate and hasattr(manager, "_load_plugin_metadata"):
            metadata = manager._load_plugin_metadata(str(directory))
            if not metadata or metadata.name != name:
                raise ValueError("原生元数据与插件标识不一致")
        plugin = manager.context.get_registered_star(name)
        if plugin and (plugin.reserved or plugin.root_dir_name != name or name not in records):
            raise ValueError("不能替换宿主或发行组件")
        if name in records and candidate and records[name]["source"] != candidate["source"]:
            raise ValueError("插件来源变化，请先卸载原版本并复核授权")
        if candidate:
            from fat_fish_management.plugin_autoreview import review_install
            from fat_fish_management.plugin_features import alias_help_warnings
            if candidate.get("pending_patterns"):
                from fat_fish_management import plugin_source_adapter
                await plugin_source_adapter.prepare(instance, directory, candidate, records.get(name))
            from fat_fish_management.plugin_conflict_probe import verify
            await verify(manager, candidate)
            plugin_resume.validate_resume(instance, candidate)
            help_notes = await asyncio.to_thread(alias_help_warnings, directory, candidate)
            await review_install(instance, manager, candidate, Path(staged), source, expected,
                                 directory=directory, help_warnings=help_notes)
            if candidate.get("data_bindings"):
                from fat_fish_management.plugin_data_plan import attach
                attach(instance, candidate, records.get(name))
            if receipt is not None:
                from fat_fish_management.plugin_review import installation_notice
                from fat_fish_management.plugin_features import interactions, profiles, warnings
                installed = await asyncio.to_thread(profiles, instance, records)
                matches = interactions(name, candidate.get("features"), installed)
                from fat_fish_management import plugin_dialog
                notes = help_notes + warnings(matches)
                if await asyncio.to_thread(plugin_dialog.candidates, instance, candidate, directory=directory):
                    notes.insert(0, plugin_dialog.NOTICE)
                message = installation_notice(candidate, notes)
                if message:
                    receipt["ffa_notice"] = message
        change = prepare(instance, name, candidate, native=True, delete_data=delete_data)
        if removal:
            removal.backup = instance / (".plugin-history-" + change["token"])
        try:
            yield directory if candidate else removal
            if removal and any(removal.flags) and not removal.cleaned:
                raise ValueError("未完成原生卸载清理")
            if candidate:
                loaded = manager.context.get_registered_star(name)
                if (not loaded or loaded.root_dir_name != name or loaded.name != name
                        or (plugin and getattr(plugin, "activated", True) is False and loaded.activated)):
                    raise ValueError("插件注册失败或启停状态不符")
            elif (instance / "data/plugins" / name).exists():
                raise ValueError("原生卸载未移除插件目录")
            complete(instance, change, manager=manager)
        except BaseException:
            if removal:
                await removal.restore_preferences()
            loaded = manager.context.get_registered_star(name)
            if loaded:
                await manager._terminate_plugin(loaded)
            manager._cleanup_plugin_state(name)
            from fat_fish_management import plugin_service_adapter
            plugin_service_adapter.deactivate(instance, name)
            plugin_wheels.deactivate(instance / "data/plugins" / name)
            if (instance / "private/plugin-journal.json").exists():
                recover(instance)
            if plugin and name in inventory(instance):
                restored, error = await manager.load(specified_dir_name=name)
                if not restored:
                    raise RuntimeError(error or "旧插件恢复加载失败")
            raise
        if removal:
            from fat_fish_management import plugin_service_adapter
            plugin_service_adapter.deactivate(instance, name)
            plugin_wheels.deactivate(instance / "data/plugins" / name)
            plugin_overlay.forget(instance, name)
            removal.discard()
    # A failed optional diagnosis must never roll back a working native install.
    if candidate and help_notes:
        from fat_fish_management.plugin_feedback import after_install
        try:
            await after_install(instance, name, candidate["sha256"])
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning("Post-install review unavailable (%s)", type(exc).__name__)


def quarantine(instance, name):
    """Offline removal also handles a plugin whose code has been corrupted."""
    identifier(name)
    records = inventory(instance)
    if name not in records or (instance / "private/plugin-journal.json").exists():
        raise ValueError("插件不在收据中或存在中断事务")
    from fat_fish_management.plugin_review import clear_tools
    clear_tools(instance, name)
    target = instance / "data/plugins" / name
    backup = instance / (".plugin-quarantine-" + secrets.token_hex(12))
    backup.mkdir()
    atomic_json(backup / "receipt.json", records.pop(name))
    target.rename(backup / name)
    try:
        save(instance, records)
    except BaseException:
        (backup / name).rename(target)
        raise


def inspect_offline(instance, package):
    with normalized_package(package, instance / "private") as staged:
        return inspect_package(staged, installed=inventory(instance), wheelhouse=instance / "private/plugin-wheels")


def revoke(instance, name):
    if name in inventory(instance):
        quarantine(instance, name)
    plugin_overlay.forget(instance, name)


def rollback(instance, name):
    identifier(name)
    current = inventory(instance).get(name, {})
    token = current.get("previous") or ""
    if len(token) != 24 or not all(c in "0123456789abcdef" for c in token):
        raise ValueError("没有可回退的本机版本")
    backup = instance / (".plugin-history-" + token)
    if not backup.is_dir() or backup.is_junction() or backup.is_symlink():
        raise ValueError("未找到本机版本快照")
    saved = json.loads((backup / "receipt.json").read_bytes())
    previous = saved["previous"]
    if (saved["name"] != name or saved["candidate"] != current or not previous
            or previous["name"] != name or fingerprint(backup / "plugin") != previous["files"]):
        raise ValueError("回退快照与安装记录不符")
    verify_dependencies(previous)
    plugin_overlay.require_review(instance, previous)
    change = prepare(instance, name, previous)
    try:
        shutil.copytree(backup / "plugin", instance / "data/plugins" / name,
                        ignore=shutil.ignore_patterns("__pycache__"))
        # Retain the current user configuration. Downgrade must not restore old access settings.
        complete(instance, change)
    except BaseException:
        recover(instance)
        raise


def remove_web_handlers(context, module):
    """Drop callbacks belonging to this external plugin, including submodules."""
    routes = getattr(context, "registered_web_apis", None)
    if not isinstance(routes, list) or not isinstance(module, str):
        return
    parts = module.split(".")
    if len(parts) < 3 or parts[:2] != ["data", "plugins"] or not parts[2]:
        return
    prefix = ".".join(parts[:3])

    def owned(entry):
        callback = entry[1]
        origin = getattr(callback, "__module__", None)
        return isinstance(origin, str) and (origin == prefix or origin.startswith(prefix + "."))

    routes[:] = [entry for entry in routes if not owned(entry)]
