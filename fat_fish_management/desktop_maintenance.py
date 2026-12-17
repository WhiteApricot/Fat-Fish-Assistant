"""Bounded desktop maintenance. No browser-supplied paths, URLs or commands."""
import hashlib
import json
from pathlib import Path
import re
import secrets
import tempfile
import time

from .desktop_platforms import publish_json
from .lifecycle_lock import exclusive

ACTIONS = ("model-select", "segments-on", "segments-off", "backup-create",
           "backup-verify", "release-upgrade", "release-rollback")
SNAPSHOT = re.compile(r"[0-9]{8}-[0-9]{6}-[a-f0-9]{8}")
REFERENCE = re.compile(r"[A-Za-z0-9_.:-]{1,80}")


def _read(path):
    if path.resolve() != path or path.stat().st_nlink != 1:
        raise ValueError("Unsafe metadata")
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _store(instance):
    # Sibling storage avoids recursively including snapshots in later backups.
    suffix = hashlib.sha256(str(instance).encode()).hexdigest()[:16]
    store = instance.parent / (".fish-backups-" + suffix)
    if store.resolve() != store:
        raise ValueError("Invalid backup directory")
    return store


def _target(instance, release, action):
    """Only pre-staged sibling releases. The host administrator pins upgrades."""
    rollback = action == "release-rollback"
    ticket = instance / "private" / ("previous-release.json" if rollback else "release-upgrade.json")
    if not ticket.is_file():
        return None
    try:
        record = _read(ticket)
        if rollback:
            target = Path(record["release"])
        else:
            name = record["name"]
            if not re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}", name):
                return None
            target = release.parent / name
        if target.parent != release.parent or target == release or target.resolve() != target:
            return None
        checksum = _hash(target / "payload-manifest.json")
        if not rollback and checksum != record["sha256"]:
            return None
        return target, checksum
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _snapshots(instance, seal):
    store = _store(instance)
    results = []
    if store.is_dir():
        for entry in sorted(store.iterdir(), reverse=True):
            if not SNAPSHOT.fullmatch(entry.name) or entry.resolve() != entry:
                continue
            manifest = entry / "manifest.json"
            if not manifest.is_file() or manifest.resolve() != manifest:
                continue
            marker = entry / "verified.json"
            checked = marker.exists() and _read(marker) == {"release": seal, "snapshot": _hash(manifest)}
            results.append({"id": entry.name, "verified": checked})
            if len(results) == 10:
                break
    return results


def _diagnostics(instance):
    output = []
    for name, label in (("RUNNING", "核心运行标记存在"), ("DIRTY", "需要检查上次关闭状态"),
                        ("upgrade-journal.json", "有未完成的升级"), ("MIGRATED-OUT.json", "实例已迁出")):
        if (instance / "private" / name).exists():
            output.append(label)
    # Never return log lines, even when a message looks harmless.
    for name, label in (("chat.stderr.log", "错误日志"), ("chat.stdout.log", "运行日志")):
        path = instance / "logs" / name
        if path.is_file() and path.resolve() == path:
            with path.open("rb") as stream:
                stream.seek(max(path.stat().st_size - 32768, 0))
                tail = stream.read(32768).lower()
            output.append(f"{label}末尾 32 KiB 内有 {tail.count(b'error')} 处 error、{tail.count(b'warning')} 处 warning")
    return output


def _inspect(instance):
    config = instance / "data/cmd_config.json"
    if config.resolve() != config or config.stat().st_nlink != 1:
        raise ValueError("Linked config")
    before = config.read_bytes()
    cfg = json.loads(before.decode("utf-8-sig"))
    providers = [p.get("id") for p in cfg.get("provider", []) if p.get("enable") is True
                 and p.get("provider_type") == "chat_completion" and isinstance(p.get("id"), str)
                 and REFERENCE.fullmatch(p["id"]) and not p["id"].lower().startswith(("sk-", "token-"))]
    providers = [key for key in providers if sum(1 for p in cfg["provider"] if p.get("id") == key) == 1][:64]
    provider = cfg.get("agent_runner", {}).get("config", {}).get("model", {}).get("provider_id")
    segmented = cfg.get("platform_settings", {}).get("segmented_reply", {}).get("enable") is True
    release = Path(_read(instance / "instance.json")["release"])
    if not release.is_absolute() or release.resolve() != release:
        raise ValueError("Invalid active release")
    seal = _hash(release / "payload-manifest.json")
    diagnostics = _diagnostics(instance)
    editable = not any((instance / "private" / n).exists() for n in
                       ("RUNNING", "DIRTY", "upgrade-journal.json", "MIGRATED-OUT.json"))
    snapshots = _snapshots(instance, seal)
    targets = {kind: _target(instance, release, kind) for kind in ("release-rollback", "release-upgrade")}
    revision = hashlib.sha256(before + json.dumps([str(release), seal, snapshots, targets],
                                                   default=str, sort_keys=True).encode()).hexdigest()
    safe = editable and any(entry["verified"] for entry in snapshots)
    view = {"editable": editable, "revision": revision, "providers": providers,
            "provider": provider if provider in providers else None, "segmented": segmented,
            "release": seal[:12], "diagnostics": diagnostics, "snapshots": snapshots,
            "rollback": safe and bool(targets["release-rollback"]),
            "upgrade": safe and bool(targets["release-upgrade"])}
    return view, cfg, release, targets


def status(instance):
    try:
        view = _inspect(instance)[0]
        # Resource samples change independently of the configuration revision.
        try:
            import psutil
            memory = psutil.virtual_memory()
            volume = psutil.disk_usage(str(instance))
            view["resources"] = {"memoryAvailable": memory.available, "memoryTotal": memory.total,
                                 "diskFree": volume.free, "diskTotal": volume.total}
        except (ImportError, RuntimeError, OSError):
            pass
        plugins = instance / "data/plugins"
        if plugins.is_dir() and plugins.resolve() == plugins:
            view["pluginCount"] = sum(1 for child in plugins.iterdir()
                                      if child.is_dir() and child.resolve() == child and (child / "main.py").is_file())
        return view
    except (KeyError, OSError, TypeError, ValueError, AttributeError):
        return None


def apply(instance, action, revision, selection=None):
    from . import instance as storage
    if action not in ACTIONS or (selection is not None) != (action in {"model-select", "backup-verify"}):
        raise ValueError("Unexpected action")
    with exclusive(instance):
        view, config, release, targets = _inspect(instance)
        if not view["editable"] or revision != view["revision"]:
            raise ValueError("Stop the instance and refresh")
        if action == "backup-create":
            store = _store(instance)
            if not store.exists():
                store.mkdir(mode=0o700)
                storage.protect_boundary(store)
            name = time.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(4)
            storage._backup_locked(instance, store / name)
            return "已创建停机备份。请验证恢复点。"
        if action == "backup-verify":
            if selection not in {entry["id"] for entry in view["snapshots"]}:
                raise ValueError("Unknown restore point")
            store = _store(instance)
            snapshot = store / selection
            manifest = snapshot / "manifest.json"
            (snapshot / "verified.json").unlink(missing_ok=True)
            checksum = _hash(manifest)
            with tempfile.TemporaryDirectory(dir=store) as scratch:
                storage.restore(snapshot, Path(scratch) / "test", release)
            if checksum != _hash(manifest):
                raise ValueError("Changed snapshot")
            publish_json(snapshot / "verified.json", {"release": _hash(release / "payload-manifest.json"),
                                                       "snapshot": checksum})
            return "备份已在临时目录完成恢复验证。当前实例保持不变。"
        if action in targets:
            if not view[action.split("-")[1]]:
                raise ValueError("No registered release or verified backup")
            # The marker attests to an earlier restore. Check the actual payload
            # again immediately before changing the release pointer.
            store = _store(instance)
            point = next(item["id"] for item in view["snapshots"] if item["verified"])
            with tempfile.TemporaryDirectory(dir=store) as scratch:
                storage.restore(store / point, Path(scratch) / "test", release)
            _switch(instance, release, *targets[action])
            return "发行版本已切换。请启动核心并检查服务状态。"
        if action == "model-select":
            if selection not in view["providers"]:
                raise ValueError("Unregistered model")
            runner = config.setdefault("agent_runner", {}).setdefault("config", {})
            runner.setdefault("model", {})["provider_id"] = selection
        else:
            from .configure_experience import SEGMENTED
            platform = config.setdefault("platform_settings", {})
            platform.setdefault("segmented_reply", dict(SEGMENTED))["enable"] = action == "segments-on"
        if _inspect(instance)[0]["revision"] != revision:
            raise ValueError("Configuration changed")
        publish_json(instance / "data/cmd_config.json", config)
        return "已保存原生聊天配置，下次启动核心时生效。"


def _switch(instance, current, target, checksum):
    from .manage import _activate_locked
    from .instance import require_platform_gateway_release
    if _hash(target / "payload-manifest.json") != checksum:
        raise ValueError("Release changed")
    require_platform_gateway_release(target)
    # Respect the same installation pointer as the existing upgrade command.
    pointer = next((p / "installation.json" for p in instance.parents if (p / "installation.json").is_file()), None)
    if pointer:
        record = _read(pointer)
        if ((pointer.parent / record["instance"]).resolve() != instance or
                (pointer.parent / record["release"]).resolve() != current):
            raise ValueError("Installation does not own this instance")
        record["release"] = target.relative_to(pointer.parent).as_posix()
    _activate_locked(instance, target)
    if pointer:
        publish_json(pointer, record)
