"""Bound native uninstall cleanup to the recipient named in the market receipt."""
import json
from pathlib import Path
import secrets
import shutil
import stat
import sqlite3
from contextlib import closing

from fat_fish_management.plugin_inventory import atomic_json


_DATA_DIRS = ("plugin_data", "plugins_data")


def _ordinary(path, directory=True):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or path.is_mount() or (not stat.S_ISDIR(info.st_mode) if directory else
                                   not stat.S_ISREG(info.st_mode) or info.st_nlink != 1)):
        raise ValueError("插件目录或配置包含链接、共享文件或特殊文件，已停止卸载")
    return True


def _tree(path):
    if not _ordinary(path):
        return False
    for item in path.iterdir():
        if stat.S_ISDIR(item.lstat().st_mode):
            _tree(item)
        else:
            _ordinary(item, False)
    return True


def _check_id(plugin_id, name):
    if (not isinstance(plugin_id, str) or plugin_id.count("/") != 1
            or plugin_id.partition("/")[2] != name.lower() or plugin_id.startswith("/")):
        raise ValueError("插件持久化标识与卸载目标不符")


class Removal:
    def __init__(self, instance, manager, name, delete_config, delete_data):
        if type(delete_config) is not bool or type(delete_data) is not bool:
            raise ValueError("卸载选项必须由用户明确勾选")
        self.name = name
        self.manager = manager
        self.data = instance / "data"
        self.config = self.data / "config" / f"{name}_config.json"
        self.flags = (delete_config, delete_data)
        self.preferences = None
        self.saved = []
        self.cleaned = False
        self.check()

    def check(self):
        _ordinary(self.data)
        _ordinary(self.data / "plugins")
        _ordinary(self.data / "config")
        _ordinary(self.config, False)
        if Path(self.manager.plugin_store_path).absolute() != self.data / "plugins":
            raise ValueError("插件目录与受管实例不符")
        if self.flags[0] and Path(self.manager.plugin_config_path).absolute() != self.config.parent:
            raise ValueError("配置目录与受管实例不符")
        if self.flags[1]:
            for folder in _DATA_DIRS:
                _ordinary(self.data / folder)
                _tree(self.data / folder / self.name)

    async def cleanup(self, preferences, *, root_dir_name, plugin_label, plugin_id, delete_config, delete_data):
        # Upstream calls this after terminating the plugin. Recheck the actual
        # arguments and paths here because termination may have changed both.
        if (root_dir_name != self.name or delete_config is not self.flags[0]
                or delete_data is not self.flags[1] or self.cleaned):
            raise ValueError("插件卸载范围与确认选项不一致")
        if delete_data and plugin_id:
            _check_id(plugin_id, self.name)
            rows = await preferences.range_get_async("plugin", plugin_id)
            self.saved = [(row.key, row.value["val"]) for row in rows]
            self.preferences, self.plugin_id = preferences, plugin_id
            if self.saved:
                atomic_json(self.backup / "preferences.json", {"plugin": plugin_id, "items": self.saved})
        self.check()
        if delete_data:
            for folder in _DATA_DIRS:
                target = self.data / folder / self.name
                if target.exists():
                    # Only expose complete snapshots to crash recovery.
                    temporary = self.backup / (folder + ".pending")
                    shutil.copytree(target, temporary, symlinks=True)
                    _tree(temporary)
                    temporary.rename(self.backup / folder)
        await self.manager._cleanup_plugin_optional_artifacts(
            root_dir_name=root_dir_name, plugin_label=plugin_label, plugin_id=plugin_id,
            delete_config=delete_config, delete_data=delete_data)
        # AstrBot logs and suppresses optional removal failures.
        self.check()
        if ((delete_config and self.config.exists())
                or (delete_data and any((self.data / folder / self.name).exists() for folder in _DATA_DIRS))
                or (self.preferences and await preferences.range_get_async("plugin", plugin_id))):
            raise ValueError("未能完整删除所选插件配置或持久化数据")
        self.cleaned = True

    async def restore_preferences(self):
        for key, value in self.saved:
            await self.preferences.put_async("plugin", self.plugin_id, key, value)
        (self.backup / "preferences.json").unlink(missing_ok=True)

    def discard(self):
        (self.backup / "preferences.json").unlink(missing_ok=True)
        if self.flags[0]:
            (self.backup / "config.json").unlink(missing_ok=True)
        if self.flags[1]:
            for folder in _DATA_DIRS:
                if (self.backup / folder).exists():
                    shutil.rmtree(self.backup / folder)


def restore_data(instance, name, backup):
    # Normal rollback uses SharedPreferences. Offline recover-plugin runs with
    # AstrBot stopped, so restore only missing keys in the pinned SQLite store.
    snapshot = backup / "preferences.json"
    if _ordinary(snapshot, False):
        values = json.loads(snapshot.read_bytes())
        _check_id(values["plugin"], name)
        db = instance / "data/data_v4.db"
        if not _ordinary(db, False):
            raise ValueError("未找到原生插件数据库")
        with closing(sqlite3.connect(db.as_uri() + "?mode=rw", uri=True)) as conn, conn:
            conn.executemany(
                "INSERT INTO preferences(scope,scope_id,key,value,created_at,updated_at) "
                "VALUES ('plugin',?,?,?,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP) "
                "ON CONFLICT(scope,scope_id,key) DO NOTHING",
                [(values["plugin"], key, json.dumps({"val": value})) for key, value in values["items"]])
        snapshot.unlink()

    for folder in _DATA_DIRS:
        source = backup / folder
        if _tree(source):
            parent = instance / "data" / folder
            _ordinary(parent)
            parent.mkdir(exist_ok=True)
            target = parent / name
            if _ordinary(target):
                target.rename(backup / ("failed-data-" + secrets.token_hex(6)))
            source.rename(target)
