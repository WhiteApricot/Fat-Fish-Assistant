"""Native market changes. AstrBot owns the async manager lock, we own disk recovery."""
import asyncio
import json
import os
from pathlib import Path
import secrets
import shutil

from fat_fish_management.lifecycle_lock import exclusive
from fat_fish_management import plugin_wheels, plugin_overlay
from fat_fish_management.plugin_compatibility import inspect_package, verify_dependencies, source_key
from fat_fish_management.plugin_inventory import (
    PROTECTED, atomic_json, fingerprint, identifier, inventory, save,
)


def live_root(manager):
    instance = Path(os.environ["FEIYU_RUNTIME_ROOT"]).resolve()
    if Path(manager.plugin_store_path).resolve() != instance / "data/plugins":
        raise ValueError("插件目录不属于当前实例")
    return instance


def check_import(name, directory):
    """Only bundled plugins may use the release dependency policy."""
    instance = Path(os.environ["FEIYU_RUNTIME_ROOT"])
    if name in PROTECTED:
        if not (Path(os.environ["FEIYU_SOURCE_ROOT"]).parent / "plugins" / name).is_dir():
            raise ValueError("受保护组件不在已核验发行包中")
        return False
    directory = Path(directory)
    records = inventory(instance)
    journal = instance / "private/plugin-journal.json"
    row = records.get(name)
    if journal.exists():
        change = json.loads(journal.read_text())
        if change["name"] == name:
            row = change["candidate"]
    if not row:
        # Optional pinned plugins are part of the verified release.
        if (Path(os.environ["FEIYU_SOURCE_ROOT"]).parent / "plugins" / name).is_dir():
            return False
        raise ValueError("缺少插件安装收据")
    plugin_overlay.require_review(instance, row)
    verify_dependencies(row)
    if fingerprint(directory) != row["files"]:
        raise ValueError("插件文件或依赖与安装收据不符，请重新安装")
    plugin_wheels.activate(directory, row)
    return True


def prepare(instance, name, candidate):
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
    atomic_json(backup / "receipt.json", change)
    atomic_json(journal, change)
    if previous:
        target.rename(backup / "plugin")
    return change


def complete(instance, change):
    records = inventory(instance)
    name = change["name"]
    if change["candidate"]:
        row = change["candidate"]
        if fingerprint(instance / "data/plugins" / name) != row["files"]:
            raise ValueError("插件加载后文件变化，已中止安装")
        records[name] = row
    else:
        records.pop(name, None)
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
    if config.exists():
        config.rename(backup / ("failed-config-" + secrets.token_hex(6)))
    if (backup / "config.json").exists():
        shutil.copy2(backup / "config.json", config)
    complete(instance, {**change, "candidate": previous})


async def apply(manager, *, staged=None, source="", expected=None, remove=False, purge=False):
    instance = live_root(manager)
    with exclusive(instance, ".plugin-lock"):
        records = inventory(instance)
        if (instance / "private/plugin-journal.json").exists():
            raise ValueError("请先恢复中断的插件事务")
        if purge:
            raise ValueError("卸载会保留配置与数据，永久清除请另行处理")
        candidate = None
        if remove:
            name = identifier(expected)
        else:
            directory = Path(staged)
            candidate = await asyncio.to_thread(
                inspect_package, directory, source, records, wheelhouse=instance / "private/plugin-wheels"
            )
            name = candidate["name"]
            plugin_overlay.request_review(instance, candidate)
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
        if plugin:
            await manager._terminate_plugin(plugin)
        manager._cleanup_plugin_state(name)
        plugin_wheels.deactivate(instance / "data/plugins" / name)
        try:
            change = prepare(instance, name, candidate)
            if candidate:
                target = instance / "data/plugins" / name
                shutil.copytree(directory, target)
                ok, error = await manager.load(specified_dir_name=name)
                loaded = manager.context.get_registered_star(name)
                if (not ok or not loaded or loaded.root_dir_name != name or loaded.name != name
                        or (plugin and getattr(plugin, "activated", True) is False and loaded.activated)):
                    raise ValueError(error or "插件注册失败")
                readme = next((target / key for key in ("README.md", "readme.md") if (target / key).is_file()), None)
                result = {"name": name, "repo": loaded.repo,
                          "readme": readme.read_text(encoding="utf-8", errors="replace") if readme else None}
            else:
                result = None
            manager.failed_plugin_dict.pop(name, None)
            manager._rebuild_failed_plugin_info()
            complete(instance, change)
            if remove:
                plugin_overlay.forget(instance, name)
            return result
        except BaseException:
            loaded = manager.context.get_registered_star(name)
            if loaded:
                await manager._terminate_plugin(loaded)
            manager._cleanup_plugin_state(name)
            plugin_wheels.deactivate(instance / "data/plugins" / name)
            if (instance / "private/plugin-journal.json").exists():
                recover(instance)
            if plugin and name in inventory(instance):
                restored, error = await manager.load(specified_dir_name=name)
                if not restored:
                    raise RuntimeError(error or "旧插件恢复加载失败")
            raise


def quarantine(instance, name):
    """Offline removal also handles a plugin whose code has been corrupted."""
    identifier(name)
    records = inventory(instance)
    if name not in records or (instance / "private/plugin-journal.json").exists():
        raise ValueError("插件不在收据中或存在中断事务")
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
    from tempfile import TemporaryDirectory
    fingerprint(package, staged=True)
    with TemporaryDirectory() as parent:
        staged = Path(parent) / "plugin"
        shutil.copytree(package, staged)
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
