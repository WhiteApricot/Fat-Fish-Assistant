"""Shared switches and the public projection for Work v1.

Neither UI may create a grant. Paths, script definitions,
engine credentials and the existing role policy remain local to this device.
"""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from uuid import uuid4

from .policy import WorkError, reparse

GROUPS = {
    "设备与屏幕": {"device.status": "设备状态", "screen.list": "屏幕与窗口列表", "screen.capture": "截图"},
    "文件": {"file.list": "列出文件", "file.find": "查找文件", "file.stat": "文件属性",
           "file.get": "取回文件", "file.put": "写入文件"},
    "项目与脚本": {"script.run": "运行脚本", "project.lookup": "项目查询总开关", "project.find": "查找项目文件",
              "project.get": "取回项目文件", "project.run": "运行项目脚本", "project.remember": "登记项目",
              "project.list": "查看已登记项目", "project.forget": "移除项目别名", "workspace.apply": "应用补丁"},
    "智能任务": {"agent.run": "执行智能任务", "agent.models": "查看模型", "agent.sessions": "继续原有会话",
             "agent.codex": "使用 Codex", "agent.dsh": "使用 DeepSeek Harness",
             "agent.edit": "编辑工作区", "agent.computer_use": "操作电脑"},
    "桌面彩蛋": {"effect.play": "播放彩蛋总开关", "effect.fireworks": "烟花", "effect.hearts": "爱心",
             "effect.popup": "弹窗", "effect.danmaku": "滚动弹幕", "effect.floating": "浮现文字"},
}
KEYS = frozenset(key for group in GROUPS.values() for key in group)


def _file(value):
    try:
        return bool(isinstance(value, str) and Path(value).is_absolute() and Path(value).is_file())
    except (OSError, ValueError):
        return False


def _available(config):
    keys = {"device.status", "project.lookup", "project.list", "project.forget",
            "project.find", "project.get", "project.remember"}
    for name in config.get("roots", {}).values():
        try:
            root = Path(name)
            if root.is_absolute() and root.is_dir() and not reparse(root):
                keys.update(GROUPS["文件"])
                break
        except (OSError, TypeError, ValueError):
            continue
    scripts = config.get("scripts", {}).values()
    runners = config.get("project_search", {}).get("interpreters", {}).values()
    if (any(isinstance(spec, dict) and _file(spec.get("path")) and _file(spec.get("executable")) for spec in scripts)
            or any(isinstance(spec, dict) and _file(spec.get("executable")) for spec in runners)):
        keys.update(("script.run", "project.run"))
    if os.name == "nt":
        keys.update(("screen.list", "screen.capture"))
        effects = config.get("effects", {})
        if effects.get("enabled") is True and effects.get("quiet") is not True:
            keys.update(GROUPS["桌面彩蛋"])
    git = config.get("git")
    if _file(git) and config.get("workspaces"):
        keys.add("workspace.apply")
    engines = config.get("engines", {})
    for name in ("codex", "dsh"):
        options = engines.get(name) if isinstance(engines, dict) else None
        if not isinstance(options, dict) or options.get("enabled") is not True:
            continue
        executable = options.get("executable")
        if not _file(executable):
            continue
        keys.update(("agent." + name, "agent.models", "agent.run", "agent.sessions"))
        if options.get("edit_workspaces"):
            keys.add("agent.edit")
        if name == "dsh" and os.name == "nt" and options.get("desktop", {}).get("app_verified") is True:
            keys.add("agent.computer_use")
    return keys


def _db(state):
    state = Path(state)
    state.mkdir(parents=True, exist_ok=True)
    path = state / "features.sqlite3"
    if reparse(state) or (path.exists() and (reparse(path) or not path.is_file())) or path.is_symlink():
        raise WorkError("invalid_configuration")
    db = sqlite3.connect(path, timeout=2)
    try:
        db.execute("CREATE TABLE IF NOT EXISTS controls (id INTEGER PRIMARY KEY CHECK(id=1), "
                   "revision TEXT NOT NULL, paused INTEGER NOT NULL, local TEXT NOT NULL, remote TEXT NOT NULL)")
        if not db.execute("SELECT 1 FROM controls WHERE id=1").fetchone():
            db.execute("INSERT OR IGNORE INTO controls VALUES(1,?,0,'[]','[]')", (uuid4().hex,))
            db.commit()
        return db
    except Exception:
        db.close()
        raise


def _read(db):
    nonce, paused, local, remote = db.execute("SELECT revision,paused,local,remote FROM controls WHERE id=1").fetchone()
    # Older builds kept separate local and remote flags. Both now mean "off".
    off = set(json.loads(local)) | set(json.loads(remote))
    if not off <= KEYS or paused not in (0, 1):
        raise WorkError("invalid_configuration")
    return nonce, bool(paused), off


def _save(db, paused, off):
    db.execute("UPDATE controls SET revision=?,paused=?,local=?,remote=? WHERE id=1",
               (uuid4().hex, int(paused), "[]", json.dumps(sorted(off))))


def pause(state, value):
    if type(value) is not bool:
        raise WorkError("invalid_argument")
    with closing(_db(state)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        _, paused, off = _read(db)
        if paused != value:
            _save(db, value, off)


def _projection(db, available):
    nonce, paused, off = _read(db)
    # The same revision identifies both views without exposing configuration paths.
    revision = hashlib.sha256((nonce + ":" + ",".join(sorted(available))).encode()).hexdigest()[:32]
    effective = available - off
    if "effect.play" not in effective:
        available = available - (GROUPS["桌面彩蛋"].keys() - {"effect.play"})
    if "project.lookup" not in effective:
        available = {k for k in available if not k.startswith("project.") or k == "project.lookup"}
    if "script.run" not in effective:
        available = available - {"project.run"}
    if "file.get" in off:
        available = available - {"project.get"}
    if not effective.intersection(("agent.codex", "agent.dsh")):
        available = available - {"agent.run", "agent.models"}
    if "agent.run" not in available & effective:
        available = available - {"agent.edit", "agent.sessions", "agent.computer_use"}
    if "agent.dsh" not in effective:
        available = available - {"agent.computer_use"}
    rows = [{"key": key, "label": label, "group": group, "enabled": key in effective and key in available,
             "available": key in available}
            for group, labels in GROUPS.items() for key, label in labels.items()]
    return {"features": rows, "paused": paused, "revision": revision}


def snapshot(config, state, *, remote=False):
    """Return identical display-safe settings to both management surfaces."""
    with closing(_db(state)) as db:
        return _projection(db, _available(config))


def configure(config, state, key, enabled, revision, *, remote=False):
    """Compare-and-set under a cross-process write lock, returning the actual result."""
    with closing(_db(state)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        available = _available(config)
        current = _projection(db, available)
        if (type(enabled) is not bool or revision != current["revision"]
                or not any(item["key"] == key and item["available"] for item in current["features"])):
            return {**current, "accepted": False}
        _, paused, off = _read(db)
        (off.discard if enabled else off.add)(key)
        _save(db, paused, off)
        return {**_projection(db, available), "accepted": True}


def enabled_keys(settings):
    return {row["key"] for row in settings["features"] if row["enabled"]}


def allowed(keys, action, params):
    if action not in keys:
        return False
    if action == "effect.play":
        return "effect." + str(params.get("effect")) in keys
    if action == "project.lookup":
        return "project." + str(params.get("operation")) in keys
    if action in ("agent.run", "agent.models"):
        if params.get("engine") is not None and "agent." + str(params["engine"]) not in keys:
            return False
        if params.get("edit_workspace") is True and "agent.edit" not in keys:
            return False
        if params.get("computer_use") is True and "agent.computer_use" not in keys:
            return False
        if params.get("resume_task_id") is not None and "agent.sessions" not in keys:
            return False
    return True
